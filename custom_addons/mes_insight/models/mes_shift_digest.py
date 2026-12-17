import json
import logging
import re
from datetime import timedelta

import pytz
from markupsafe import Markup, escape

from odoo import models, fields, api, _

from ..tools.insight_math import (REFERENCE_PATTERN, collect_numbers, collect_references, unknown_numbers,
                                  unknown_references)

_logger = logging.getLogger(__name__)

DIGEST_PROMPT_VERSION = '5'
REPLAY_DAYS = 60
PRIORITY_ORDER = {'high': 0, 'normal': 1, 'idle': 2}
REF_MODELS = {
    'EP': 'mes.incident.episode',
    'A': 'mes.action',
    'T': 'mes.task',
    'OB': 'mes.incident.observation',
}
SECTIONS = [
    ('machine', 'Machines And Recurring Problems'),
    ('operator', 'Operators'),
    ('tasks', 'Open Tasks'),
]

DIGEST_SYSTEM = (
    "You write the production report of a cone factory for managers and technicians. The input is JSON "
    "prepared by the MES for the period in period.hours. Write one or two short sentences per machine about "
    "what changed in the period: what got worse, what got better, problems that came back and how the same "
    "problem was fixed before and whether that fix held. Then write findings about operators when the input "
    "has any: support needed, strengths and unique skills, with the amount of data behind them. Then a short "
    "summary of the whole floor. Start each machine with changes_vs_previous_7_days, highest severity first: "
    "say in words what is wrong, in which shift it mostly happened and whether it has stopped; stops count by "
    "how often they happen, not by duration; write conclusions, not data, with a number only when it carries "
    "the point and never a list of rates. Mention notable changes of the machine totals and the long_running "
    "problems. Write every text in each language listed in languages, in the field named "
    "text_<code> or summary_<code>. Rules: use only numbers that appear in the input, exactly as they are; do "
    "not compute new numbers; put the ref of every episode, fix, task or observation you mention in square "
    "brackets, for example [EP12] or [A7]; refer to people only by their code in square brackets, for example "
    "[E5]; machines with priority idle are mentioned only when ran is true, and briefly; machines where "
    "nothing changed get no line; when an operator finding has confidence low, say that there is little "
    "data; do not judge people, describe the numbers.")


def iso(moment):
    return fields.Datetime.to_string(moment) if moment else None


def digest_schema(codes):
    texts = {'text_%s' % code: {'type': 'string'} for code in codes}
    summaries = {'summary_%s' % code: {'type': 'string'} for code in codes}
    return {
        'type': 'object',
        'properties': dict(summaries, **{
            'machines': {'type': 'array', 'items': {
                'type': 'object', 'properties': dict(texts, machine={'type': 'string'}),
                'required': ['machine'] + list(texts)}},
            'operators': {'type': 'array', 'items': {
                'type': 'object', 'properties': dict(texts, ref={'type': 'string'}),
                'required': ['ref'] + list(texts)}},
        }),
        'required': list(summaries) + ['machines', 'operators'],
    }


class MesShiftDigest(models.Model):
    _name = 'mes.shift.digest'
    _description = 'Production Report'
    _order = 'date_to desc, id desc'

    name = fields.Char(string='Report', compute='_compute_name')
    company_id = fields.Many2one('res.company', string='Company', required=True, index=True)
    period_hours = fields.Integer(string='Period (h)', required=True, default=24)
    date_from = fields.Datetime(string='From', required=True)
    date_to = fields.Datetime(string='Until', required=True, index=True)
    report_date = fields.Date(string='Report Date', index=True)
    languages = fields.Char(string='Languages', help="Language codes the report was written in.")
    origin = fields.Selection([('ai', 'AI'), ('template', 'Template')], string='Written By', required=True,
                              default='template')
    llm_run_id = fields.Many2one('mes.llm.run', string='AI Call', ondelete='set null')
    context_json = fields.Text(string='Input Data', readonly=True)
    summaries = fields.Text(string='Summaries', readonly=True)
    line_ids = fields.One2many('mes.shift.digest.line', 'digest_id', string='Lines')
    body = fields.Html(string='Report Text', compute='_compute_body', sanitize=False)
    validation = fields.Text(string='Check Notes', readonly=True)
    sent_at = fields.Datetime(string='Last Sent', readonly=True)

    @api.depends('report_date', 'period_hours')
    @api.depends_context('lang')
    def _compute_name(self):
        for digest in self:
            label = _("Weekly report %s") if digest.period_hours > 24 else _("Daily report %s")
            digest.name = label % (fields.Date.to_string(digest.report_date) or '')

    def _language_codes(self):
        self.ensure_one()
        return [code for code in (self.languages or '').split(',') if code]

    def _pick_language(self, code):
        codes = self._language_codes()
        if code in codes:
            return code
        prefix = (code or '')[:2]
        return next((item for item in codes if item[:2] == prefix), codes[0] if codes else 'en_US')

    @api.depends('line_ids.texts', 'summaries', 'languages')
    def _compute_body(self):
        for digest in self:
            digest.body = digest._render(digest._pick_language(self.env.lang))

    def _summary(self, code):
        self.ensure_one()
        return json.loads(self.summaries or '{}').get(code) or ''

    def _render(self, code, sections=None, machines=None):
        self.ensure_one()
        digest = self.with_context(lang=code)
        sections = sections or [key for key, _label in SECTIONS]
        lines = self.line_ids.filtered(lambda line: line.section in sections and line.review_state != 'wrong')
        if machines:
            lines = lines.filtered(lambda line: line.section != 'machine' or line.machine_id in machines)
        parts = []
        summary = self._summary(code)
        if summary and not machines:
            parts.append(Markup('<p><strong>%s</strong></p>') % self._linked(summary))
        for key in sections:
            chosen = lines.filtered(lambda line: line.section == key)
            if not chosen:
                continue
            items = Markup('').join(Markup('<li>%s</li>') % self._linked(line._text(code)) for line in chosen)
            parts.append(Markup('<h4>%s</h4><ul>%s</ul>') % (digest._section_label(key), items))
        if not parts:
            parts.append(Markup('<p>%s</p>') % digest._nothing_label())
        return Markup('').join(parts)

    def _section_label(self, key):
        return {
            'machine': _("Machines And Recurring Problems"),
            'operator': _("Operators"),
            'tasks': _("Open Tasks"),
        }[key]

    def _nothing_label(self):
        return _("Nothing changed in this period.")

    def _linked(self, text):
        names = {}
        codes = {int(code[1:]) for code in REFERENCE_PATTERN.findall(text or '') if re.fullmatch(r'E\d+', code)}
        for employee in self.env['hr.employee'].sudo().browse(codes).exists():
            names['E%s' % employee.id] = employee.name
        base = self.get_base_url()

        def drop_echo(match):
            name = names.get('E%s' % match.group(1), '')
            return match.group(0) if match.group(2).strip().lower() != name.lower() else '[E%s]' % match.group(1)

        text = re.sub(r'\[E(\d+)\]\s*\(([^)]*)\)', drop_echo, text or '')
        for code, name in names.items():
            text = re.sub(r'%s\s*\[%s\]' % (re.escape(name), code), '[%s]' % code, text, flags=re.IGNORECASE)
        text = re.sub(r'(\[E\d+\])(?:[\s,;:]*\1)+', r'\1', text)
        first = {}
        for match in re.finditer(r'\[(E\d+)\]', text):
            first.setdefault(match.group(1), match.start())

        def drop_citation(match):
            if match.start(1) - 1 > first[match.group(1)]:
                return match.group(2)
            return match.group(0)

        text = re.sub(r'\s*\[(E\d+)\]([.;,!?)]|\s*$)', drop_citation, text)

        def replace(match):
            code = match.group(1)
            if code in names:
                return '\x00%s\x01' % names[code]
            prefix = re.match(r'[A-Z]+', code).group(0)
            model = REF_MODELS.get(prefix)
            if not model:
                return match.group(0)
            return '\x02%s|%s|%s\x03' % (model, code[len(prefix):], code)

        marked = REFERENCE_PATTERN.sub(replace, text or '')
        html = str(escape(marked))
        html = re.sub('\x00(.*?)\x01', r'<strong>\1</strong>', html)
        html = re.sub('\x02(.*?)\\|(\\d+)\\|(.*?)\x03',
                      lambda match: '<a href="%s/web#model=%s&amp;id=%s&amp;view_type=form">[%s]</a>' % (
                          base, match.group(1), match.group(2), match.group(3)), html)
        return Markup(html)

    @api.model
    def action_write_now(self):
        engine = self.env['mes.insight.engine'].sudo()
        company = self.env.company
        codes = self.env['mes.insight.subscription'].sudo()._all_language_codes(company, 24)
        digest = engine._build_digest(company, 24, codes)
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': digest.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_rewrite(self):
        for digest in self:
            digest.line_ids.unlink()
            self.env['mes.insight.engine'].sudo()._write_digest(digest, use_cache=False)


class MesShiftDigestLine(models.Model):
    _name = 'mes.shift.digest.line'
    _description = 'Line Of A Production Report'
    _order = 'sequence, id'

    digest_id = fields.Many2one('mes.shift.digest', string='Report', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='digest_id.company_id', store=True, string='Company', index=True)
    sequence = fields.Integer(default=10)
    section = fields.Selection(SECTIONS, string='Section', required=True)
    machine_id = fields.Many2one('mrp.workcenter', string='Machine', ondelete='set null')
    employee_id = fields.Many2one('hr.employee', string='Employee', ondelete='set null')
    texts = fields.Text(string='Texts', help="The line in every language of the report.")
    text_display = fields.Text(string='Text', compute='_compute_text_display', inverse='_inverse_text_display')
    origin = fields.Selection([('ai', 'AI'), ('template', 'Template')], string='Written By', default='template')
    review_state = fields.Selection([('auto', 'Not Reviewed'), ('useful', 'Useful'), ('wrong', 'Wrong')],
                                    string='Review', default='auto', required=True)

    def _text(self, code):
        self.ensure_one()
        texts = json.loads(self.texts or '{}')
        return texts.get(code) or texts.get('en_US') or next(iter(texts.values()), '')

    @api.depends('texts')
    @api.depends_context('lang')
    def _compute_text_display(self):
        for line in self:
            line.text_display = line._text(line.digest_id._pick_language(self.env.lang)) if line.digest_id else ''

    def _inverse_text_display(self):
        for line in self:
            texts = json.loads(line.texts or '{}')
            texts[line.digest_id._pick_language(self.env.lang)] = line.text_display or ''
            line.texts = json.dumps(texts, ensure_ascii=False)

    def action_useful(self):
        self.write({'review_state': 'useful'})

    def action_wrong(self):
        self.write({'review_state': 'wrong'})


class MesInsightEngine(models.AbstractModel):
    _inherit = 'mes.insight.engine'

    @api.model
    def _observation_entry(self, observation):
        entry = {'ref': 'OB%s' % observation.id, 'problem': observation.incident_id.name,
                 'kind': observation.kind, 'level': observation.level, 'shift': observation.shift_id.name,
                 'shift_date': fields.Date.to_string(observation.shift_date), 'run_hours': observation.runtime_hours}
        if observation.kind == 'stop':
            entry.update(stops_per_hour=observation.stops_per_hour, usual_stops_per_hour=observation.stops_per_hour_base,
                         downtime_pct=observation.downtime_pct, usual_downtime_pct=observation.downtime_pct_base,
                         extra_minutes=observation.excess_minutes, extra_stops=observation.excess_stops)
            base, value = observation.downtime_pct_base, observation.downtime_pct
        else:
            entry.update(pieces_per_hour=observation.rate, usual_pieces_per_hour=observation.rate_base,
                         extra_pieces=observation.excess_pieces)
            base, value = observation.rate_base, observation.rate
        if base > 0:
            entry['times_usual'] = round(value / base, 1)
        return entry

    @api.model
    def _action_entry(self, link):
        action = link.action_id
        return {
            'ref': 'A%s' % action.id,
            'when': iso(action.moment),
            'type': action.action_type,
            'what': action.name,
            'target': action.target_label,
            'by': '[E%s]' % action.employee_id.id if action.employee_id else None,
            'source': action.source,
            'effect': link.effect or None,
            'durability': link.durability or None,
            'run_days_held': link.run_days if link.durability in ('durable', 'temporary') else None,
        }

    @api.model
    def _episode_entry(self, episode, with_history=True):
        entry = {
            'ref': 'EP%s' % episode.id,
            'problem': episode.incident_id.name,
            'occurrence': episode.sequence_no,
            'state': episode.state,
            'started': iso(episode.date_start),
            'back_to_normal': iso(episode.date_end) if episode.state == 'closed' else None,
            'bad_shifts': episode.bad_shifts,
            'worst_level': episode.peak_level,
            'days_since_previous': episode.days_since_previous if episode.previous_id else None,
            'fixes': [self._action_entry(link) for link in episode.link_ids.filtered('is_primary')
                      .sorted('moment')],
        }
        if with_history:
            earlier = self.env['mes.incident.episode'].sudo().search([
                ('incident_id', '=', episode.incident_id.id), ('date_start', '<', episode.date_start)],
                order='date_start desc', limit=3)
            entry['earlier'] = [self._episode_entry(previous, with_history=False) for previous in earlier]
            stats = self.env['mes.fix.stat'].sudo().search([('incident_id', '=', episode.incident_id.id)])
            entry['fix_record'] = [{'type': stat.action_type, 'target': stat.target_label, 'times': stat.attempts,
                                    'durable': stat.durable, 'temporary': stat.temporary,
                                    'no_effect': stat.no_effect, 'median_run_days_held': stat.median_days}
                                   for stat in stats]
        return entry

    @api.model
    def _machine_context(self, machine, date_from, date_to):
        Observation = self.env['mes.incident.observation'].sudo()
        Episode = self.env['mes.incident.episode'].sudo()
        run_hours = machine._get_runtime_hours(date_from, date_to)
        observations = Observation.search([('machine_id', '=', machine.id), ('window_start', '>=', date_from),
                                           ('window_start', '<', date_to)])
        worse = self._strongest(observations.filtered(
            lambda item: item.level in ('critical', 'new') or (item.level == 'warning' and item.episode_id)))
        better = self._strongest(observations.filtered(lambda item: item.level == 'improved'))
        episodes = Episode.search([('machine_id', '=', machine.id), '|', ('state', '=', 'open'),
                                   ('closed_at', '>=', date_from)], order='date_start')
        hours = max(1, min(int(round((date_to - date_from).total_seconds() / 3600.0)), 168))
        changes = self._changes(machine, hours, 7, 6) if date_to >= fields.Datetime.now() - timedelta(hours=1) \
            else {'worse': [], 'better': []}
        assistant = self.env['mes.insight.assistant']
        if not (worse or better or episodes or run_hours or changes['worse'] or changes['better']):
            return None
        return {
            'changes_vs_previous_7_days': {
                'totals': changes.get('totals'),
                'worse': [assistant._compact_change(row) for row in changes['worse']],
                'better': [assistant._compact_change(row) for row in changes['better'][:4]],
                'long_running': changes.get('long_running') or [],
            },
            'machine': machine.name,
            'priority': machine.insight_priority,
            'ran': run_hours > 0.5,
            'run_hours': round(run_hours, 1),
            'worse': [self._observation_entry(item) for item in worse],
            'better': [self._observation_entry(item) for item in better],
            'episodes': [self._episode_entry(episode) for episode in episodes],
        }

    @api.model
    def _operator_context(self, company, employees=None, machines=None, include_neutral=False):
        domain = [('company_id', '=', company.id)]
        if not include_neutral:
            domain.append(('verdict', '!=', 'neutral'))
        if employees:
            domain.append(('employee_id', 'in', employees.ids))
        if machines:
            domain.append(('machine_id', 'in', machines.ids))
        return [{
            'ref': 'E%s' % row.employee_id.id, 'machine': row.machine_id.name, 'finding': row.verdict,
            'metric': row.metric, 'reason': row.subject or None, 'employee_value': row.own_value,
            'typical_operator_value': row.peer_value, 'employee_cases': row.own_n,
            'operators_compared': row.peer_n, 'employee_run_hours': row.own_hours,
            'difference_total': row.excess, 'confidence': row.confidence, 'period_days': row.period_days,
        } for row in self.env['mes.operator.insight'].sudo().search(domain)]

    @api.model
    def _task_context(self, company, date_to, machines=None):
        domain = [('company_id', '=', company.id), ('parent_id', '=', False), ('machine_id', '!=', False),
                  ('state', 'not in', ('done', 'cancel', 'help_completed'))]
        if machines:
            domain.append(('machine_id', 'in', machines.ids))
        return [{'ref': 'T%s' % task.id, 'machine': task.machine_id.name, 'title': task.name, 'type': task.task_type,
                 'age_days': round((date_to - task.create_date).total_seconds() / 86400.0, 1)}
                for task in self.env['mes.task'].sudo().search(domain, order='create_date', limit=40)]

    @api.model
    def _insight_context(self, company, date_to, hours, machines=None, with_operators=True):
        date_from = date_to - timedelta(hours=hours)
        domain = [('company_id', 'in', (company.id, False)), ('machine_settings_id', '!=', False)]
        if machines:
            domain.append(('id', 'in', machines.ids))
        found = self.env['mrp.workcenter'].sudo().search(domain)
        tz = pytz.timezone(company.tz or 'UTC')
        result = {
            'period': {'from': iso(date_from), 'to': iso(date_to), 'hours': hours, 'timezone': tz.zone},
            'machines': [],
            'operators': self._operator_context(company, machines=machines) if with_operators else [],
            'open_tasks': self._task_context(company, date_to, machines),
        }
        for machine in sorted(found, key=lambda item: (PRIORITY_ORDER.get(item.insight_priority, 1), item.name)):
            entry = self._machine_context(machine, date_from, date_to)
            if entry:
                result['machines'].append(entry)
        return result

    @api.model
    def _strongest(self, observations):
        best = {}
        for observation in observations:
            current = best.get(observation.incident_id.id)
            if not current or abs(observation.z_score) > abs(current.z_score):
                best[observation.incident_id.id] = observation
        return sorted(best.values(), key=lambda item: -abs(item.z_score))[:6]

    @api.model
    def _build_digest(self, company, hours, codes, date_to=None, use_cache=True):
        date_to = date_to or fields.Datetime.now()
        tz = pytz.timezone(company.tz or 'UTC')
        context = self._insight_context(company, date_to, hours)
        digest = self.env['mes.shift.digest'].sudo().create({
            'company_id': company.id,
            'period_hours': hours,
            'date_from': date_to - timedelta(hours=hours),
            'date_to': date_to,
            'report_date': pytz.utc.localize(date_to).astimezone(tz).date(),
            'languages': ','.join(codes or ['en_US']),
            'context_json': json.dumps(context, ensure_ascii=False, indent=1),
        })
        self._write_digest(digest, use_cache=use_cache)
        return digest

    @api.model
    def _write_digest(self, digest, use_cache=True):
        context = json.loads(digest.context_json)
        company = digest.company_id
        codes = digest._language_codes() or ['en_US']
        written, run, notes = None, False, []
        if self.env['mes.llm.run']._configured(company) and (context['machines'] or context['operators']):
            written, run, notes = self._digest_ai(context, company, digest, codes, use_cache)
        lines = self._digest_template(context, codes)
        origin = 'template'
        if written:
            origin = 'ai'
            by_machine = {item.get('machine'): item for item in written['machines']}
            by_ref = {item.get('ref'): item for item in written['operators']}
            for line in lines:
                if line['section'] == 'machine':
                    ai_line = by_machine.get(line['machine'])
                    if ai_line is None:
                        line['skip'] = True
                    elif ai_line['ok']:
                        line.update(texts={code: ai_line['text_%s' % code] for code in codes}, origin='ai')
                elif line['section'] == 'operator' and by_ref.get(line['ref'], {}).get('ok'):
                    line.update(texts={code: by_ref[line['ref']]['text_%s' % code] for code in codes}, origin='ai')
        names = {machine.name: machine.id for machine in self.env['mrp.workcenter'].sudo().search([])}
        Line = self.env['mes.shift.digest.line'].sudo()
        for index, line in enumerate(lines):
            if line.get('skip'):
                continue
            Line.create({
                'digest_id': digest.id, 'sequence': index, 'section': line['section'],
                'machine_id': names.get(line.get('machine')) or False,
                'employee_id': int(line['ref'][1:]) if line['section'] == 'operator' else False,
                'texts': json.dumps(line['texts'], ensure_ascii=False), 'origin': line.get('origin', 'template'),
            })
        summaries = {code: self.with_context(lang=code)._template_summary(context) for code in codes}
        if written and written['summary_ok']:
            summaries = {code: written['summary_%s' % code] for code in codes}
        digest.write({'origin': origin, 'llm_run_id': run.id if run else False,
                      'summaries': json.dumps(summaries, ensure_ascii=False),
                      'validation': '\n'.join(notes) or False})

    @api.model
    def _digest_ai(self, context, company, digest, codes, use_cache):
        sent = self.env['mes.llm.run']._pseudonymizer(company).data(context)
        allowed_numbers = collect_numbers(sent)
        allowed_refs = collect_references(sent) | set(REFERENCE_PATTERN.findall(json.dumps(sent)))
        machines = {item['machine'] for item in context['machines']}
        languages = {lang.code: lang.name for lang in self.env['res.lang'].sudo().with_context(active_test=False)
                     .search([('code', 'in', codes)])}
        payload = dict(context, languages=[{'code': code, 'name': languages.get(code, code)} for code in codes])
        schema = digest_schema(codes)
        notes = []
        checked, run = None, False
        for attempt in range(2):
            result, run = self.env['mes.llm.run']._call(
                'digest', DIGEST_SYSTEM, payload, schema, company=company,
                prompt_version=DIGEST_PROMPT_VERSION, record=digest, use_cache=use_cache and attempt == 0)
            if run.state != 'done':
                notes.append(_("AI call failed: %s", run.error or ''))
                return None, run, notes
            problems = []
            checked = {'machines': [], 'operators': []}
            for item in result.get('machines') or []:
                issues = self._text_issues(item, codes, allowed_numbers, allowed_refs)
                if item.get('machine') not in machines:
                    issues.append('unknown machine %s' % item.get('machine'))
                checked['machines'].append(dict(item, ok=not issues))
                problems += ['%s: %s' % (item.get('machine'), issue) for issue in issues]
            for item in result.get('operators') or []:
                issues = self._text_issues(item, codes, allowed_numbers, allowed_refs)
                if item.get('ref') not in allowed_refs:
                    issues.append('unknown person %s' % item.get('ref'))
                checked['operators'].append(dict(item, ok=not issues))
                problems += ['%s: %s' % (item.get('ref'), issue) for issue in issues]
            summary = {'text_%s' % code: result.get('summary_%s' % code) or '' for code in codes}
            summary_issues = self._text_issues(summary, codes, allowed_numbers, allowed_refs)
            checked['summary_ok'] = not summary_issues
            for code in codes:
                checked['summary_%s' % code] = summary['text_%s' % code]
            problems += ['summary: %s' % issue for issue in summary_issues]
            if not problems:
                return checked, run, notes
            run._reject('\n'.join(problems))
            notes.append(_("Attempt %(attempt)s rejected: %(problems)s", attempt=attempt + 1,
                           problems='; '.join(problems)))
            payload = dict(payload, previous_answer_problems=problems)
        return checked, run, notes

    @api.model
    def _text_issues(self, item, codes, allowed_numbers, allowed_refs):
        issues = []
        for code in codes:
            text = item.get('text_%s' % code)
            if not text:
                issues.append('text_%s is empty' % code)
                continue
            numbers = unknown_numbers(text, allowed_numbers)
            if numbers:
                issues.append('text_%s has numbers not in the input: %s' % (code, ', '.join(numbers)))
            references = unknown_references(text, allowed_refs)
            if references:
                issues.append('text_%s has refs not in the input: %s' % (code, ', '.join(references)))
        return issues

    @api.model
    def _template_summary(self, context):
        worse = sum(len(machine['worse']) for machine in context['machines'])
        better = sum(len(machine['better']) for machine in context['machines'])
        returned = sum(1 for machine in context['machines'] for episode in machine['episodes']
                       if episode['occurrence'] > 1 and episode['state'] == 'open')
        return _("Worse than usual: %(worse)s, better than usual: %(better)s, problems that came back: "
                 "%(returned)s.", worse=worse, better=better, returned=returned)

    @api.model
    def _template_observation(self, entry):
        if entry['kind'] == 'stop':
            return _("%(problem)s: %(stops)s stops per run hour (usual %(usual_stops)s) [%(ref)s]",
                     problem=entry['problem'], stops=entry['stops_per_hour'], usual_stops=entry['usual_stops_per_hour'],
                     ref=entry['ref'])
        return _("%(problem)s: %(pieces)s pieces per run hour (usual %(usual)s) [%(ref)s]",
                 problem=entry['problem'], pieces=entry['pieces_per_hour'], usual=entry['usual_pieces_per_hour'],
                 ref=entry['ref'])

    @api.model
    def _template_change(self, entry):
        if entry.get('unit', '').startswith('stops'):
            text = _("%(subject)s: %(now)s stops per run hour, usually %(before)s",
                     subject=entry['subject'], now=entry['now'], before=entry['usual'])
        else:
            text = _("%(subject)s: %(now)s pieces per run hour, usually %(before)s",
                     subject=entry['subject'], now=entry['now'], before=entry['usual'])
        if entry.get('mostly_in'):
            text += _(", mostly in %s", entry['mostly_in'])
        if entry.get('status') == 'stopped' and entry.get('last_seen'):
            text += _(", not seen since %s", entry['last_seen'][11:])
        return text

    @api.model
    def _durability_label(self, value):
        return {
            'durable': _("held"),
            'temporary': _("came back"),
            'no_effect': _("did not help"),
            'pending': _("too early to tell"),
        }.get(value, '-')

    @api.model
    def _template_episode(self, episode):
        if episode['occurrence'] <= 1:
            return None
        earlier_fixes = [fix for earlier in episode.get('earlier', []) for fix in earlier['fixes']
                         if fix['type'] != 'note']
        if not earlier_fixes:
            return _("%(problem)s came back (occurrence %(number)s), no earlier fixes on record [%(ref)s]",
                     problem=episode['problem'], number=episode['occurrence'], ref=episode['ref'])
        fix = earlier_fixes[-1]
        return _("%(problem)s came back (occurrence %(number)s) [%(ref)s]; last time: %(what)s %(by)s [%(fix)s], "
                 "result: %(result)s", problem=episode['problem'], number=episode['occurrence'], ref=episode['ref'],
                 what=fix['what'], by=fix['by'] or '', fix=fix['ref'], result=self._durability_label(fix['durability']))

    @api.model
    def _finding_label(self, finding):
        return {
            'gap': _("needs support"),
            'strength': _("strength"),
            'unique': _("unique skill"),
        }.get(finding, finding)

    @api.model
    def _template_texts(self, context, code):
        engine = self.with_context(lang=code)
        texts = {}
        for machine in context['machines']:
            if machine['priority'] == 'idle' and not machine['ran']:
                continue
            parts = []
            changes = machine.get('changes_vs_previous_7_days') or {}
            if changes.get('worse'):
                parts.append(_("Rose against the previous 7 days: %s") % '; '.join(
                    engine._template_change(entry) for entry in changes['worse'][:3]))
            if changes.get('better'):
                parts.append(_("Fell against the previous 7 days: %s") % '; '.join(
                    engine._template_change(entry) for entry in changes['better'][:2]))
            if machine['worse']:
                parts.append(_("Worse: %s") % '; '.join(
                    engine._template_observation(entry) for entry in machine['worse'][:3]))
            if machine['better']:
                parts.append(_("Better: %s") % '; '.join(
                    engine._template_observation(entry) for entry in machine['better'][:2]))
            for episode in machine['episodes']:
                text = engine._template_episode(episode)
                if text:
                    parts.append(text)
            if parts:
                texts[('machine', machine['machine'])] = '. '.join(parts) + '.'
        metrics = dict(self.env['mes.operator.insight']._fields['metric']._description_selection(engine.env))
        grouped = {}
        for row in context['operators']:
            grouped.setdefault(row['ref'], []).append(row)
        for ref, rows in grouped.items():
            parts = []
            for row in rows[:4]:
                if row['finding'] == 'unique':
                    parts.append(_("%(machine)s unique skill: %(subject)s, done %(times)s times%(note)s",
                                   machine=row['machine'] or '', subject=row['reason'] or '', times=row['employee_cases'],
                                   note=_(", little data") if row['confidence'] == 'low' else ''))
                    continue
                parts.append(_("%(machine)s %(finding)s: %(subject)s, %(own)s against %(typical)s for a typical "
                               "operator%(note)s", machine=row['machine'] or '',
                               finding=engine._finding_label(row['finding']),
                               subject=row['reason'] or metrics.get(row['metric'], row['metric']),
                               own=row['employee_value'], typical=row['typical_operator_value'],
                               note=_(", little data") if row['confidence'] == 'low' else ''))
            texts[('operator', ref)] = '[%s] ' % ref + '; '.join(parts) + '.'
        if context['open_tasks']:
            texts[('tasks', '')] = '; '.join(
                _("[%(ref)s] %(title)s (%(machine)s, %(age)s days)", ref=task['ref'], title=task['title'],
                  machine=task['machine'], age=task['age_days']) for task in context['open_tasks'][:15])
        return texts

    @api.model
    def _digest_template(self, context, codes):
        per_language = {code: self.with_context(lang=code)._template_texts(context, code) for code in codes}
        lines = []
        for section, key in per_language[codes[0]]:
            line = {'section': section, 'texts': {code: per_language[code][(section, key)] for code in codes}}
            if section == 'machine':
                line['machine'] = key
            elif section == 'operator':
                line['ref'] = key
            lines.append(line)
        return lines

    @api.model
    def _cron_run(self):
        stopped = []
        engine = self.with_context(mes_insight_commit=True, mes_insight_stopped=stopped)._with_deadline()
        for company in self.env['res.company'].sudo().search([]):
            errors = []
            try:
                engine.with_context(mes_insight_errors=errors)._run_company(company)
            except Exception as error:
                _logger.exception("Insight run failed for company %s", company.name)
                self.env.cr.rollback()
                errors.append(str(error))
            company.sudo().write({'mes_insight_last_run': fields.Datetime.now(),
                                  'mes_insight_last_error': '\n'.join(errors)[:4000] or False})
            self.env.cr.commit()
        if stopped:
            _logger.info("Insights: the run stopped at its time limit and continues in a minute")
            cron = self.env.ref('mes_insight.ir_cron_mes_insight', raise_if_not_found=False)
            if cron:
                cron.sudo()._trigger(fields.Datetime.now() + timedelta(minutes=1))
                self.env.cr.commit()

    @api.model
    def _run_pipeline(self, company):
        if not self._detect(company):
            return False
        if not self._collect_actions(company):
            return False
        self._link_actions(company)
        self._evaluate_links(company)
        self._rebuild_catalogue()
        self._checkpoint()
        return True

    @api.model
    def _run_company(self, company):
        company = company.sudo()
        if company.mes_insight_replay_state == 'requested':
            self._replay_prepare(company)
        if not self._run_pipeline(company):
            return
        if company.mes_insight_replay_state == 'running':
            if self._pending_docs(company):
                return
            self._replay_finish(company)
            return
        if self._out_of_time():
            return
        self._refresh_operators(company)
        self._checkpoint()
        if self._out_of_time():
            return
        self.env['mes.insight.subscription'].sudo()._send_due(company)

    @api.model
    def _replay_prepare(self, company, days=None):
        cutoff = fields.Datetime.now() - timedelta(days=days or REPLAY_DAYS)
        machines = self.env['mrp.workcenter'].sudo().search([('company_id', '=', company.id)], order='id')
        reviewed = json.loads(company.mes_insight_replay_reviewed or '[]')
        earliest = min(cutoff, company.mes_insight_replay_from or cutoff)
        for machine in machines:
            start = self._replay_start(machine, cutoff)
            earliest = min(earliest, start)
            reviewed += self._replay_reset(machine, start)
        unique = {(item['action'], item['incident']): item for item in reviewed}
        company.write({'mes_insight_replay_state': 'running', 'mes_insight_replay_from': earliest,
                       'mes_insight_replay_reviewed': json.dumps(list(unique.values())), 'mes_insight_replay_lost': 0,
                       'mes_insight_replay_finished': False})
        self._checkpoint()

    @api.model
    def _replay_reset(self, machine, start):
        now = fields.Datetime.now()
        settled = self._settled_before()
        anomaly = self.env['mes.anomaly.report'].sudo()
        docs = self.env['mes.machine.performance'].sudo().search(
            [('machine_id', '=', machine.id), ('shift_id', '!=', False),
             ('date', '>=', (start - timedelta(days=1)).date())])
        windows = {doc.id: anomaly._doc_window(doc) for doc in docs}
        docs = docs.filtered(lambda doc: windows[doc.id][0] >= start and windows[doc.id][1] <= settled)
        if not docs:
            return []
        episodes = self.env['mes.incident.episode'].sudo().search(
            [('machine_id', '=', machine.id), ('date_start', '>=', start)])
        links = self.env['mes.action.link'].sudo().search([('episode_id', 'in', episodes.ids)])
        reviewed = [{
            'action': link.action_id.id,
            'incident': link.incident_id.id,
            'review_state': link.review_state,
            'start': fields.Datetime.to_string(link.episode_id.date_start),
            'end': fields.Datetime.to_string(link.episode_id.date_end or link.episode_id.closed_at or now),
        } for link in links.filtered(lambda item: item.review_state in ('confirmed', 'wrong'))]
        links.write({'active': False, 'is_primary': False, 'superseded_at': now})
        episodes.write({'active': False, 'superseded_at': now})
        self.env['mes.incident.observation'].sudo().search(
            [('machine_id', '=', machine.id), ('window_start', '>=', start)]).write(
            {'active': False, 'superseded_at': now})
        self.env['mes.fix.stat'].sudo().search([('machine_id', '=', machine.id)]).unlink()
        docs.write({'insight_done': False})
        return reviewed

    @api.model
    def _replay_finish(self, company):
        stored = json.loads(company.mes_insight_replay_reviewed or '[]')
        reviewed = [{
            'action': self.env['mes.action'].sudo().browse(item['action']),
            'incident': self.env['mes.incident'].sudo().browse(item['incident']).exists(),
            'review_state': item['review_state'],
            'start': fields.Datetime.to_datetime(item['start']),
            'end': fields.Datetime.to_datetime(item['end']),
        } for item in stored]
        lost = self._restore_reviewed([item for item in reviewed if item['incident']])
        self._link_actions(company)
        self._evaluate_links(company)
        self._rebuild_catalogue()
        self._rebuild_operators(company)
        company.write({'mes_insight_replay_state': 'done', 'mes_insight_replay_from': False,
                       'mes_insight_replay_reviewed': False, 'mes_insight_replay_lost': len(lost),
                       'mes_insight_replay_finished': fields.Datetime.now()})
        self._checkpoint()

    @api.model
    def _replay_start(self, machine, cutoff):
        Episode = self.env['mes.incident.episode'].sudo()
        start = cutoff
        while True:
            crossing = Episode.search([
                ('machine_id', '=', machine.id), ('date_start', '<', start),
                '|', '|', ('state', '=', 'open'), ('date_end', '>', start), ('closed_at', '>', start)],
                order='date_start', limit=1)
            if not crossing:
                return start
            start = crossing.date_start

    @api.model
    def _successor_episode(self, incident, start, end, moment):
        candidates = self.env['mes.incident.episode'].sudo().search([('incident_id', '=', incident.id)])
        now = fields.Datetime.now()
        best, best_overlap = None, 0.0
        for episode in candidates:
            finish = episode.date_end or episode.closed_at or now
            overlap = (min(end, finish) - max(start, episode.date_start)).total_seconds()
            if overlap > best_overlap:
                best, best_overlap = episode, overlap
        if best:
            return best
        hours = incident.machine_id.company_id.mes_insight_link_hours or 24
        for episode in candidates.sorted('date_start', reverse=True):
            finish = episode.date_end or episode.closed_at or now
            if episode.date_start <= moment <= finish + timedelta(hours=hours):
                return episode
        return None

    @api.model
    def _restore_reviewed(self, reviewed):
        Link = self.env['mes.action.link'].sudo()
        lost = []
        for item in reviewed:
            action = item['action'].exists()
            if not action:
                continue
            episode = self._successor_episode(item['incident'], item['start'], item['end'], action.moment)
            if not episode:
                lost.append(item)
                _logger.info("Replay: the %s link of fix %s to %s has no matching occurrence any more",
                             item['review_state'], action.id, item['incident'].name)
                continue
            link = Link.search([('action_id', '=', action.id), ('episode_id', '=', episode.id)], limit=1)
            if not link:
                link = Link.create({'action_id': action.id, 'episode_id': episode.id, 'score': 1.0,
                                    'target_score': 1.0, 'time_score': 1.0})
            if item['review_state'] == 'confirmed':
                link.action_confirm()
            else:
                link.write({'review_state': 'wrong', 'is_primary': False})
        return lost
