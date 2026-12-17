import hashlib
import json
import logging
from datetime import datetime, time, timedelta

import pytz

from odoo import models, fields, api
from odoo.tools import html2plaintext
from odoo.addons.mes_core.models.mes_anomaly_report import metric_floors

from ..tools.insight_math import baseline, best_links, durability_class, effect_class, median, text_targets
from .mes_action import ACTION_TYPES

_logger = logging.getLogger(__name__)

SOURCE_DAYS = 120
AI_CALL_MARGIN = 15
RATE_UNITS = {'downtime_pct': (0.6, 'min/h'), 'stops_per_hour': (1.0, 'stops/h'), 'rate': (1.0, 'pcs/h')}
EXTRACT_PROMPT_VERSION = '1'
TYPE_CODES = [code for code, _label in ACTION_TYPES]

EXTRACT_SYSTEM = (
    "You read maintenance texts from a cone factory: MaintainX work orders, help requests, operator comments "
    "on machine stops and records of replaced parts. Return every concrete action that somebody did on the "
    "machine (cleaned, adjusted, replaced, changed format, reset, planned maintenance) or, when the text only "
    "describes a cause or a symptom, one action of type note. Rules: use only ids from the catalog of this "
    "machine; when the text names no catalog item, leave the target fields null; never invent ids; the "
    "evidence must list the refs of the items the action was read from; time_ref is the ref of the item that "
    "tells when the work was done, or null when no item tells it; performer is a people code or null; the "
    "summary is one short English sentence; confidence is between 0 and 1.")

EXTRACT_SCHEMA = {
    'type': 'object',
    'properties': {
        'actions': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'summary': {'type': 'string'},
                    'action_type': {'type': 'string', 'enum': TYPE_CODES},
                    'time_ref': {'type': ['string', 'null']},
                    'count_id': {'type': ['integer', 'null']},
                    'event_id': {'type': ['integer', 'null']},
                    'part_id': {'type': ['integer', 'null']},
                    'piece_id': {'type': ['integer', 'null']},
                    'wheel': {'type': ['integer', 'null']},
                    'module': {'type': ['integer', 'null']},
                    'performer': {'type': ['string', 'null']},
                    'evidence': {'type': 'array', 'items': {'type': 'string'}},
                    'confidence': {'type': 'number'},
                },
                'required': ['summary', 'action_type', 'evidence', 'confidence'],
            },
        },
    },
    'required': ['actions'],
}


def source_hash(parts):
    return hashlib.sha256('\x1f'.join(str(part) for part in parts).encode()).hexdigest()


class MesActionSource(models.Model):
    _name = 'mes.action.source'
    _description = 'Text Already Read For Fixes'

    source_key = fields.Char(required=True, index=True)
    source_hash = fields.Char(required=True)
    origin = fields.Selection([('rule', 'Structured Data'), ('ai', 'AI')], required=True)
    llm_run_id = fields.Many2one('mes.llm.run', ondelete='set null')

    _sql_constraints = [('source_key_uniq', 'unique(source_key)', 'The source is already listed.')]


class MesInsightEngine(models.AbstractModel):
    _inherit = 'mes.insight.engine'

    @api.model
    def _people(self, employees):
        return [{'code': 'E%s' % employee.id, 'role': role} for employee, role in employees if employee]

    @api.model
    def _catalog(self, machine):
        settings = machine.machine_settings_id
        counts = settings.count_tag_ids.mapped('count_id') if settings else self.env['mes.counts']
        since = fields.Datetime.now() - timedelta(days=90)
        events = self.env['mes.performance.alarm'].sudo().search(
            [('performance_id.machine_id', '=', machine.id), ('start_time', '>=', since)]).mapped('loss_id')
        parts = self.env['mes.workcenter.part'].sudo().search([('workcenter_id', '=', machine.id)]).mapped('part_id')
        parts |= counts.mapped('part_id') | events.mapped('part_id')
        pieces = parts.mapped('piece_ids')
        return {
            'counts': [{'id': count.id, 'name': count.complete_name, 'wheel': count.wheel or None,
                        'module': count.module or None, 'part_id': count.part_id.id or None,
                        'piece_id': count.piece_id.id or None} for count in counts],
            'events': [{'id': event.id, 'name': event.complete_name, 'part_id': event.part_id.id or None,
                        'piece_id': event.piece_id.id or None} for event in events],
            'parts': [{'id': part.id, 'name': part.name, 'wheel_number': part.wheel_number or None,
                       'modules': part.modules_amount or None} for part in parts],
            'pieces': [{'id': piece.id, 'name': piece.name, 'part_id': piece.part_id.id} for piece in pieces],
        }

    @api.model
    def _operator_at(self, machine, moment):
        entry = self.env['mes.performance.login.entry'].sudo().search([
            ('workcenter_id', '=', machine.id), ('role', '=', 'operator'), ('login_at', '<=', moment),
            '|', ('logout_at', '=', False), ('logout_at', '>', moment)], order='login_at desc', limit=1)
        return entry.employee_id

    @api.model
    def _task_sources(self, since):
        tasks = self.env['mes.task'].sudo().search([
            ('machine_id', '!=', False), ('parent_id', '=', False),
            '|', ('create_date', '>=', since), ('write_date', '>=', since)])
        sources = []
        for task in tasks:
            items = []
            description = html2plaintext(task.description or '').strip()
            head = ' · '.join(part for part in [task.name, task.reason_snapshot or '', description,
                                                task.operator_description or ''] if part)
            items.append({'ref': 'T%s' % task.id, 'time': task.create_date, 'author': None, 'text': head})
            people = [(task.assigned_id, 'assignee')]
            for contribution in task.reason_contribution_ids:
                items.append({'ref': 'C%s' % contribution.id, 'time': contribution.create_date,
                              'author': contribution.employee_id, 'text': contribution.format_line()})
                people.append((contribution.employee_id, contribution.role))
            history = task.status_history_ids | task.child_ids.mapped('status_history_ids')
            for entry in history.sorted('change_date'):
                if entry.comment:
                    items.append({'ref': 'H%s' % entry.id, 'time': entry.change_date,
                                  'author': entry.employee_id, 'text': entry.comment})
                    people.append((entry.employee_id, 'author'))
            if task.operator_confirmation_comment:
                items.append({'ref': 'K%s' % task.id, 'time': task.operator_confirmed_at or task.write_date,
                              'author': None, 'text': task.operator_confirmation_comment})
            intervals = self.env['mes.task.work.interval'].sudo().search(
                [('task_id', 'in', (task | task.child_ids).ids)], order='start_time')
            for interval in intervals:
                people.append((interval.employee_id, 'technician'))
                items.append({'ref': 'W%s' % interval.id, 'time': interval.start_time, 'author': interval.employee_id,
                              'text': 'Technician worked on the machine from %s to %s' % (
                                  fields.Datetime.to_string(interval.start_time),
                                  fields.Datetime.to_string(interval.end_time) if interval.end_time else 'now')})
            worker = intervals[:1].employee_id or task.assigned_id
            rule_moment = intervals[:1].start_time or next(
                (item['time'] for item in items[1:] if item['time']), task.create_date)
            hints = {
                'event_id': task.reason_event_id.id or None,
                'count_id': task.reason_count_id.id or None,
                'part_id': task.part_id.id or None,
                'piece_id': task.piece_ids.id if len(task.piece_ids) == 1 else None,
            }
            sources.append({
                'key': 'task:%s' % task.id,
                'work': [(interval.start_time, interval.end_time or interval.start_time) for interval in intervals],
                'source': 'help' if task.task_type == 'kiosk_help' else 'maintainx',
                'record': task,
                'machine': task.machine_id,
                'items': items,
                'people': people,
                'hints': hints,
                'rule': [{'name': task.name, 'moment': rule_moment, 'employee': worker, 'type': 'other',
                          'hints': hints, 'evidence': 'T%s' % task.id, 'known': bool(intervals)}],
            })
        return sources

    @api.model
    def _alarm_sources(self, since):
        alarms = self.env['mes.performance.alarm'].sudo().search(
            [('comment', '!=', False), ('comment', '!=', ''), ('start_time', '>=', since)], order='start_time')
        by_doc = {}
        for alarm in alarms:
            by_doc.setdefault(alarm.performance_id, []).append(alarm)
        sources = []
        for doc, doc_alarms in by_doc.items():
            items, people, rule = [], [], []
            for alarm in doc_alarms:
                operator = self._operator_at(doc.machine_id, alarm.start_time)
                people.append((operator, 'operator'))
                items.append({'ref': 'S%s' % alarm.id, 'time': alarm.start_time, 'author': operator,
                              'text': '%s: %s' % (alarm.loss_id.complete_name, alarm.comment)})
                rule.append({'name': alarm.comment, 'moment': alarm.start_time, 'employee': operator,
                             'type': 'note', 'hints': {'event_id': alarm.loss_id.id}, 'evidence': 'S%s' % alarm.id,
                             'known': True})
            sources.append({'key': 'doc:%s' % doc.id, 'source': 'alarm', 'record': doc, 'machine': doc.machine_id,
                            'items': items, 'people': people, 'hints': {}, 'rule': rule})
        return sources

    @api.model
    def _component_sources(self, since):
        if 'mes.machine.component' not in self.env:
            return []
        tz_cache = {}
        components = self.env['mes.machine.component'].sudo().search([('date_installed', '>=', since.date())])
        sources = []
        for component in components:
            machine = component.workcenter_id
            slot = component.slot_id
            tz = tz_cache.setdefault(machine.company_id.id, pytz.timezone(machine.company_id.tz or 'UTC'))
            moment = tz.localize(datetime.combine(component.date_installed, time(12, 0))).astimezone(
                pytz.utc).replace(tzinfo=None)
            text = ' · '.join(part for part in [
                'Installed %s' % slot.component_type_id.name, slot.system_id.name, slot.position_id.name or '',
                'P/N %s' % (component.part_number or '-'), 'S/N %s' % (component.serial_number or '-'),
                component.note or ''] if part)
            hints = text_targets(' '.join([slot.system_id.name or '', slot.position_id.name or '']))
            sources.append({
                'key': 'component:%s' % component.id, 'source': 'component', 'record': component,
                'machine': machine,
                'items': [{'ref': 'P%s' % component.id, 'time': moment, 'author': None, 'text': text}],
                'people': [], 'hints': hints,
                'rule': [{'name': text, 'moment': moment, 'employee': False, 'type': 'replace', 'hints': hints,
                          'evidence': 'P%s' % component.id}],
            })
        return sources

    @api.model
    def _pm_sources(self, since):
        downtimes = self.env['mes.planned.downtime'].sudo().with_context(active_test=False).search([
            ('rule_type', '=', 'one_time'), ('date_start', '>=', since), ('date_start', '<=', fields.Datetime.now())])
        sources = []
        for downtime in downtimes:
            text = ' · '.join(part for part in [downtime.name, downtime.event_id.complete_name or ''] if part)
            hints = text_targets(text)
            for machine in downtime.machine_ids:
                sources.append({
                    'key': 'pm:%s:%s' % (downtime.id, machine.id), 'source': 'pm', 'record': downtime,
                    'machine': machine,
                    'items': [{'ref': 'D%s' % downtime.id, 'time': downtime.date_start, 'author': None,
                               'text': text}],
                    'people': [], 'hints': hints,
                    'rule': [{'name': text, 'moment': downtime.date_start, 'employee': False, 'type': 'pm',
                              'hints': hints, 'evidence': 'D%s' % downtime.id, 'known': True}],
                })
        return sources

    @api.model
    def _collect_actions(self, companies=None):
        since = fields.Datetime.now() - timedelta(days=SOURCE_DAYS)
        sources = (self._task_sources(since) + self._alarm_sources(since) + self._component_sources(since)
                   + self._pm_sources(since))
        Source = self.env['mes.action.source'].sudo()
        budget = {}
        for source in sources:
            company = source['machine'].company_id or self.env.company
            if companies and company not in companies:
                continue
            ai_ready = self.env['mes.llm.run']._configured(company) and source['source'] != 'pm'
            version = source_hash([EXTRACT_PROMPT_VERSION, source['machine'].id, sorted(source['hints'].items())]
                                  + ['%s|%s|%s' % (item['ref'], item['time'], item['text']) for item in source['items']])
            known = Source.search([('source_key', '=', source['key'])], limit=1)
            if known and known.source_hash == version and (known.origin == 'ai' or not ai_ready):
                continue
            use_ai = ai_ready and budget.get(company.id, 0) < (company.mes_insight_calls_per_run or 40)
            if use_ai and sum(budget.values()) and \
                    self._time_left() < (company.mes_insight_timeout or 90) + AI_CALL_MARGIN:
                stopped = self.env.context.get('mes_insight_stopped')
                if stopped is not None:
                    stopped.append(True)
                return False
            if use_ai:
                budget[company.id] = budget.get(company.id, 0) + 1
            try:
                with self.env.cr.savepoint():
                    self._store_source(source, known, version, use_ai, company)
            except Exception as error:
                _logger.exception("Insights: fixes could not be read from %s", source['key'])
                self._note_error(company, 'fixes from %s: %s' % (source['key'], error))
            self._checkpoint()
            if self._out_of_time():
                return False
        return True

    @api.model
    def _store_source(self, source, known, version, use_ai, company):
        origin, run, actions = 'rule', False, None
        if use_ai:
            actions, run = self._extract_ai(source, company)
            if actions is not None:
                origin = 'ai'
        if actions is None:
            actions = self._rule_actions(source)
        self._replace_actions(source, actions, version, origin, run)
        values = {'source_hash': version, 'origin': origin, 'llm_run_id': run.id if run else False}
        if known:
            known.write(values)
        else:
            self.env['mes.action.source'].sudo().create(dict(values, source_key=source['key']))
        return len(actions)

    @api.model
    def _rule_actions(self, source):
        result = []
        for rule in source['rule']:
            hints = dict(rule['hints'])
            if source['source'] in ('maintainx', 'help', 'alarm'):
                for key, value in text_targets(rule['name']).items():
                    hints.setdefault(key, value)
            result.append({
                'name': (rule['name'] or '-')[:250],
                'moment': rule['moment'],
                'moment_known': bool(rule.get('known')),
                'action_type': rule['type'],
                'count_id': hints.get('count_id') or False,
                'event_id': hints.get('event_id') or False,
                'part_id': hints.get('part_id') or False,
                'piece_id': hints.get('piece_id') or False,
                'wheel': hints.get('wheel') or 0,
                'module': hints.get('module') or 0,
                'employee_id': rule['employee'].id if rule['employee'] else False,
                'evidence': self._evidence_text(source, [rule['evidence']]),
                'confidence': 0.5 if rule['type'] != 'note' else 0.4,
            })
        return result

    @api.model
    def _evidence_text(self, source, refs):
        by_ref = {item['ref']: item for item in source['items']}
        return '\n'.join('[%s] %s' % (ref, by_ref[ref]['text']) for ref in refs if ref in by_ref)

    @api.model
    def _extract_ai(self, source, company):
        machine = source['machine']
        catalog = self._catalog(machine)
        people = {}
        for employee, role in source['people']:
            if employee:
                people.setdefault('E%s' % employee.id, {'code': 'E%s' % employee.id, 'role': role})
        payload = {
            'machine': machine.name,
            'source': source['source'],
            'hints': {key: value for key, value in source['hints'].items() if value},
            'catalog': catalog,
            'people': list(people.values()),
            'items': [{'ref': item['ref'], 'time': fields.Datetime.to_string(item['time']) if item['time'] else None,
                       'author': 'E%s' % item['author'].id if item['author'] else None, 'text': item['text']}
                      for item in source['items']],
        }
        result, run = self.env['mes.llm.run']._call(
            'extract', EXTRACT_SYSTEM, payload, EXTRACT_SCHEMA, company=company,
            prompt_version=EXTRACT_PROMPT_VERSION, record=source['record'])
        if run.state != 'done':
            return None, run
        actions, problems = self._validate_extraction(result, source, catalog, people)
        if problems:
            run.sudo().write({'validation': '\n'.join(problems)})
        return actions, run

    @api.model
    def _validate_extraction(self, result, source, catalog, people):
        ids = {
            'count_id': {item['id']: item for item in catalog['counts']},
            'event_id': {item['id']: item for item in catalog['events']},
            'part_id': {item['id']: item for item in catalog['parts']},
            'piece_id': {item['id']: item for item in catalog['pieces']},
        }
        by_ref = {item['ref']: item for item in source['items']}
        employees = {code: int(code[1:]) for code in people}
        actions, problems = [], []
        raw_actions = result.get('actions') if isinstance(result, dict) else None
        for index, raw in enumerate(raw_actions if isinstance(raw_actions, list) else []):
            if not isinstance(raw, dict):
                problems.append('action %s dropped: not an object' % index)
                continue
            raw_evidence = raw.get('evidence')
            if isinstance(raw_evidence, str):
                raw_evidence = [raw_evidence]
            evidence = [ref for ref in (raw_evidence if isinstance(raw_evidence, list) else [])
                        if isinstance(ref, str) and ref in by_ref]
            if not evidence:
                problems.append('action %s dropped: no valid evidence' % index)
                continue
            values = {}
            for field_name, known in ids.items():
                value = raw.get(field_name)
                if value in (None, 0, False, ''):
                    continue
                if isinstance(value, str) and value.isdigit():
                    value = int(value)
                if not isinstance(value, int) or value not in known:
                    problems.append('action %s: %s %s is not in the catalog' % (index, field_name, value))
                    continue
                values[field_name] = value
            piece = ids['piece_id'].get(values.get('piece_id'))
            if piece and values.get('part_id') and piece['part_id'] != values['part_id']:
                problems.append('action %s: piece does not belong to the part' % index)
                values.pop('piece_id')
            for field_name in ('wheel', 'module'):
                value = raw.get(field_name)
                if isinstance(value, int) and 0 < value < 100:
                    values[field_name] = value
            count = ids['count_id'].get(values.get('count_id'))
            if count:
                values.setdefault('wheel', count['wheel'] or 0)
                values.setdefault('module', count['module'] or 0)
            time_ref = raw.get('time_ref') if isinstance(raw.get('time_ref'), str) and raw.get('time_ref') in by_ref \
                else None
            moment_item = by_ref[time_ref] if time_ref else by_ref[evidence[0]]
            moment = moment_item['time'] or fields.Datetime.now()
            work = source.get('work') or []
            if work and not any(start - timedelta(hours=1) <= moment <= finish + timedelta(hours=1)
                                for start, finish in work):
                moment, time_ref = work[0][0], 'work'
            action_type = raw.get('action_type') if raw.get('action_type') in TYPE_CODES else 'other'
            performer = employees.get(raw.get('performer')) if isinstance(raw.get('performer'), str) else None
            summary = raw.get('summary') if isinstance(raw.get('summary'), str) else None
            confidence = raw.get('confidence')
            actions.append({
                'name': self.env['mes.llm.run']._reveal(summary or moment_item['text'] or '-')[:250],
                'moment': moment,
                'moment_known': bool(time_ref),
                'action_type': action_type,
                'count_id': values.get('count_id') or False,
                'event_id': values.get('event_id') or False,
                'part_id': values.get('part_id') or False,
                'piece_id': values.get('piece_id') or False,
                'wheel': values.get('wheel') or 0,
                'module': values.get('module') or 0,
                'employee_id': performer or False,
                'evidence': self._evidence_text(source, evidence),
                'confidence': max(0.0, min(1.0, confidence)) if isinstance(confidence, (int, float)) else 0.5,
            })
        return actions, problems

    @api.model
    def _replace_actions(self, source, actions, version, origin, run):
        Action = self.env['mes.action'].sudo()
        existing = Action.search([('source_key', '=', source['key'])])
        existing.filtered(lambda action: action.review_state == 'auto').unlink()
        record = source['record']
        for values in actions:
            Action.create(dict(values, machine_id=source['machine'].id, source=source['source'],
                               source_key=source['key'], source_hash=version, origin=origin,
                               llm_run_id=run.id if run else False,
                               source_ref='%s,%s' % (record._name, record.id)))

    @api.model
    def _link_actions(self, companies=None):
        Action = self.env['mes.action'].sudo()
        Link = self.env['mes.action.link'].sudo()
        Episode = self.env['mes.incident.episode'].sudo()
        now = fields.Datetime.now()
        actions = Action.search([('review_state', '!=', 'wrong'),
                                 ('moment', '>=', now - timedelta(days=SOURCE_DAYS))])
        if companies:
            actions = actions.filtered(lambda action: (action.company_id or self.env.company) in companies)
        Link.search([('action_id', 'in', actions.ids), ('review_state', '=', 'auto')]).unlink()
        for machine in actions.mapped('machine_id'):
            company = machine.company_id or self.env.company
            after_hours = company.mes_insight_link_hours or 24
            episodes = Episode.search([('machine_id', '=', machine.id)])
            prepared = [{'id': episode.id, 'subject': episode.incident_id._subject(), 'start': episode.date_start,
                         'end': episode.date_end if episode.state == 'closed' else None} for episode in episodes]
            kept = {(link.action_id.id, link.episode_id.id) for link in Link.search([
                ('action_id.machine_id', '=', machine.id), ('review_state', '!=', 'auto')])}
            for action in actions.filtered(lambda item: item.machine_id == machine):
                for score, by_target, by_time, episode_id in best_links(action._targets(), prepared, after_hours, now):
                    if (action.id, episode_id) in kept:
                        continue
                    Link.create({'action_id': action.id, 'episode_id': episode_id, 'score': score,
                                 'target_score': by_target, 'time_score': by_time})
        self._pick_primary(actions)

    @api.model
    def _pick_primary(self, actions):
        for action in actions:
            links = action.link_ids.filtered(lambda link: link.review_state != 'wrong')
            confirmed = links.filtered(lambda link: link.review_state == 'confirmed')
            best = confirmed[:1] or links.sorted(lambda link: (-link.score, -link.id))[:1]
            (action.link_ids - best).filtered('is_primary').write({'is_primary': False})
            if best and not best.is_primary:
                best.is_primary = True

    @api.model
    def _evaluate_links(self, companies=None):
        Link = self.env['mes.action.link'].sudo()
        links = Link.search([('is_primary', '=', True)])
        if companies:
            links = links.filtered(lambda link: (link.machine_id.company_id or self.env.company) in companies)
        anomaly = self.env['mes.anomaly.report'].sudo()
        settled = self._settled_before()
        for machine in links.mapped('machine_id'):
            company = machine.company_id or self.env.company
            limits = self._limits(company)
            machine_links = links.filtered(lambda link: link.machine_id == machine)
            first = min(machine_links.mapped('moment')) - timedelta(days=21)
            docs = self.env['mes.machine.performance'].sudo().search([
                ('machine_id', '=', machine.id), ('shift_id', '!=', False), ('date', '>=', first.date())])
            windows = {doc.id: anomaly._doc_window(doc) for doc in docs}
            docs = docs.filtered(lambda doc: windows[doc.id][1] <= settled)
            facts = self._doc_facts(machine, docs, windows, settled)
            ordered = sorted((doc for doc in docs if facts[doc.id]['runtime'] >= 30 * 60),
                             key=lambda doc: windows[doc.id][0])
            for link in machine_links:
                self._evaluate_link(link, ordered, windows, facts, company, limits, settled)

    @api.model
    def _evaluate_link(self, link, ordered, windows, facts, company, limits, settled):
        action, episode = link.action_id, link.episode_id
        if action.action_type == 'note':
            link.write({'effect': False, 'durability': False, 'rate_before': 0.0, 'rate_after': 0.0,
                        'rate_unit': False, 'run_days': 0.0, 'returned_episode_id': False})
            return
        incident = episode.incident_id
        moment = action.moment
        if not action.moment_known and episode.date_end:
            moment = episode.date_end
        subject = incident.loss_id.id if incident.kind == 'stop' else incident.count_id.id or 0
        count = max(1, company.mes_insight_effect_shifts or 3)
        series = {doc.id: self._series_values(facts[doc.id], incident.kind, subject) for doc in ordered}
        before = [doc for doc in ordered if windows[doc.id][0] < moment and series[doc.id] is not None][-count:]
        after = [doc for doc in ordered if windows[doc.id][0] >= moment and series[doc.id] is not None][:count]
        hours = [facts[doc.id]['runtime'] / 3600.0 for doc in before + after]
        average_hours = sum(hours) / len(hours) if hours else 0.0
        bases = {metric: value for metric, value in self._link_baseline(episode, ordered, windows, series).items()
                 if metric != 'downtime_pct'}

        def material(metric, delta):
            if metric == 'stops_per_hour':
                return delta * average_hours >= limits['stops']
            if metric == 'downtime_pct':
                return delta / 100.0 * average_hours * 60.0 >= limits['minutes']
            return delta * average_hours >= limits['pieces']

        effect, row = effect_class([series[doc.id] for doc in before], [series[doc.id] for doc in after], bases,
                                   metric_floors(average_hours or 1.0), material) if bases else ('no_data', None)
        returned = self.env['mes.incident.episode'].sudo().search(
            [('incident_id', '=', incident.id), ('date_start', '>', moment)], order='date_start', limit=1)
        horizon = returned.date_start if returned else settled
        run_dates = {windows[doc.id][0].date() for doc in ordered
                     if moment <= windows[doc.id][0] < horizon and facts[doc.id]['runtime'] >= 3600}
        durability = durability_class(effect, len(run_dates), bool(returned), company.mes_insight_durable_days or 14)
        factor, unit = RATE_UNITS.get(row['metric'], (1.0, '')) if row else (1.0, '')
        link.write({
            'effect': effect,
            'durability': durability,
            'rate_before': round(row['before'] * factor, 2) if row else 0.0,
            'rate_after': round(row['after'] * factor, 2) if row and row['after'] is not None else 0.0,
            'rate_normal': round(row['normal_top'] * factor, 2) if row else 0.0,
            'rate_unit': unit or False,
            'run_days': len(run_dates),
            'returned_episode_id': returned.id or False,
        })

    @api.model
    def _link_baseline(self, episode, ordered, windows, series):
        if episode.baseline:
            stored = json.loads(episode.baseline)
            if all(isinstance(value, dict) and 'center' in value for value in stored.values()):
                return stored
        past = [series[doc.id] for doc in ordered
                if windows[doc.id][0] < episode.date_start and series[doc.id] is not None][-20:]
        if not past:
            return {}
        return {metric: baseline([values[metric] for values in past]) for metric in past[0]}

    @api.model
    def _rebuild_catalogue(self):
        Stat = self.env['mes.fix.stat'].sudo()
        links = self.env['mes.action.link'].sudo().search([
            ('is_primary', '=', True), ('action_id.action_type', '!=', 'note'),
            ('action_id.review_state', '!=', 'wrong')])
        groups = {}
        for link in links:
            key = (link.incident_id.id, link.action_id.action_type, link.action_id.target_label)
            groups.setdefault(key, []).append(link)
        Stat.search([]).unlink()
        for (incident_id, action_type, target), members in groups.items():
            classes = [link.durability for link in members]
            held = [link.run_days for link in members if link.durability in ('durable', 'temporary')]
            judged = [value for value in classes if value in ('durable', 'temporary', 'no_effect')]
            Stat.create({
                'machine_id': members[0].machine_id.id,
                'incident_id': incident_id,
                'target_label': target,
                'action_type': action_type,
                'attempts': len(members),
                'durable': classes.count('durable'),
                'temporary': classes.count('temporary'),
                'no_effect': classes.count('no_effect'),
                'pending': classes.count('pending'),
                'durable_share': round(100.0 * classes.count('durable') / len(judged), 1) if judged else 0.0,
                'median_days': median(held) if held else 0.0,
                'performers': ', '.join(sorted({link.employee_id.name for link in members if link.employee_id})),
                'last_done': max(link.moment for link in members),
            })
