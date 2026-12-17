import json
import logging
import time
from datetime import timedelta

from odoo import models, fields, api
from odoo.tools import config

from odoo.addons.mes_core.models.mes_anomaly_report import metric_floors, slice_totals

from ..tools.insight_math import assess_against, baseline, step_episode, worst_level
from .mes_incident import incident_key

_logger = logging.getLogger(__name__)

HISTORY_DAYS = 45
MAX_SAMPLES = 20
MIN_RUNTIME_SEC = 30 * 60
SETTLE_MINUTES = 30
PENDING_DAYS = 60
DETECT_CHUNK = 30
TIME_SHARE = 0.6
DEFAULT_SECONDS = 600


class MesMachinePerformance(models.Model):
    _inherit = 'mes.machine.performance'

    insight_done = fields.Boolean(string='Checked For Insights', copy=False, index=True)


class MesInsightEngine(models.AbstractModel):
    _name = 'mes.insight.engine'
    _description = 'Insight Engine'

    @api.model
    def _limits(self, company):
        return {
            'minutes': company.mes_anomaly_min_minutes,
            'stops': company.mes_anomaly_min_stops,
            'pieces': company.mes_anomaly_min_pieces,
        }

    @api.model
    def _time_budget(self):
        if not config.get('workers'):
            return {'cpu': DEFAULT_SECONDS, 'real': DEFAULT_SECONDS}
        cpu = config.get('limit_time_cpu') or 0
        real = config.get('limit_time_real_cron') or 0
        if real <= 0:
            real = config.get('limit_time_real') or 0
        return {'cpu': cpu * TIME_SHARE if cpu > 0 else DEFAULT_SECONDS,
                'real': real * TIME_SHARE if real > 0 else DEFAULT_SECONDS}

    @api.model
    def _with_deadline(self):
        budget = self._time_budget()
        return self.with_context(mes_insight_deadline={'cpu': time.process_time() + budget['cpu'],
                                                       'real': time.monotonic() + budget['real']})

    @api.model
    def _time_left(self):
        deadline = self.env.context.get('mes_insight_deadline')
        if not deadline:
            return float('inf')
        return min(deadline['cpu'] - time.process_time(), deadline['real'] - time.monotonic())

    @api.model
    def _out_of_time(self):
        deadline = self.env.context.get('mes_insight_deadline')
        if not deadline:
            return False
        if time.process_time() >= deadline['cpu'] or time.monotonic() >= deadline['real']:
            stopped = self.env.context.get('mes_insight_stopped')
            if stopped is not None:
                stopped.append(True)
            return True
        return False

    @api.model
    def _checkpoint(self):
        if self.env.context.get('mes_insight_commit'):
            self.env.cr.commit()

    @api.model
    def _note_error(self, company, text):
        _logger.error("Insights, %s: %s", company.name, text)
        errors = self.env.context.get('mes_insight_errors')
        if errors is not None:
            errors.append(text)

    @api.model
    def _settled_before(self):
        return fields.Datetime.now() - timedelta(minutes=SETTLE_MINUTES)

    @api.model
    def _detect(self, companies=None):
        companies = companies or self.env['res.company'].sudo().search([])
        Doc = self.env['mes.machine.performance'].sudo()
        anomaly = self.env['mes.anomaly.report'].sudo()
        settled = self._settled_before()
        self._retire_ignored()
        pending = self._pending_docs(companies, settled)
        windows = {doc.id: anomaly._doc_window(doc) for doc in pending}
        for machine in pending.mapped('machine_id'):
            machine_docs = pending.filtered(lambda doc: doc.machine_id == machine).sorted(
                lambda doc: windows[doc.id][0])
            for index in range(0, len(machine_docs), DETECT_CHUNK):
                chunk = machine_docs[index:index + DETECT_CHUNK]
                try:
                    with self.env.cr.savepoint():
                        self._detect_machine(machine, chunk, settled)
                except Exception as error:
                    _logger.exception("Insights: detection failed on %s", machine.name)
                    self._note_error(machine.company_id, 'detection on %s: %s' % (machine.name, error))
                    chunk.write({'insight_done': True})
                self._checkpoint()
                if self._out_of_time():
                    return False
        return True

    @api.model
    def _retire_ignored(self):
        ignored, _routine = self.env['mes.event']._insight_roles()
        if not ignored:
            return
        now = fields.Datetime.now()
        episodes = self.env['mes.incident.episode'].sudo().search(
            [('state', '=', 'open'), ('incident_id.loss_id', 'in', list(ignored))])
        self.env['mes.action.link'].sudo().search([('episode_id', 'in', episodes.ids)]).write(
            {'active': False, 'is_primary': False, 'superseded_at': now})
        episodes.write({'active': False, 'superseded_at': now})

    @api.model
    def _pending_docs(self, companies, settled=None):
        settled = settled or self._settled_before()
        floor = fields.Date.context_today(self) - timedelta(days=PENDING_DAYS)
        replay = [company.mes_insight_replay_from.date() for company in companies.sudo()
                  if company.mes_insight_replay_from]
        if replay:
            floor = min([floor] + replay)
        anomaly = self.env['mes.anomaly.report'].sudo()
        pending = self.env['mes.machine.performance'].sudo().search([
            ('insight_done', '=', False),
            ('shift_id', '!=', False),
            ('date', '>=', floor),
            ('machine_id.company_id', 'in', companies.ids),
        ])
        return pending.filtered(lambda doc: anomaly._doc_window(doc)[1] <= settled)

    @api.model
    def _detect_machine(self, machine, pending, settled):
        Doc = self.env['mes.machine.performance'].sudo()
        anomaly = self.env['mes.anomaly.report'].sudo()
        earliest_date = min(pending.mapped('date')) - timedelta(days=HISTORY_DAYS + 2)
        docs = Doc.search([('machine_id', '=', machine.id), ('shift_id', '!=', False),
                           ('date', '>=', earliest_date), ('date', '<=', max(pending.mapped('date')))])
        windows = {doc.id: anomaly._doc_window(doc) for doc in docs}
        docs = docs.filtered(lambda doc: windows[doc.id][1] <= settled)
        facts = self._doc_facts(machine, docs, windows, settled)
        earliest = min(windows[doc.id][0] for doc in docs)
        gapped = anomaly._gapped(docs, windows, earliest, settled)
        state = self._machine_state(machine)
        ordered = docs.sorted(lambda doc: windows[doc.id][0])
        for doc in pending:
            if doc.id in windows and doc.id in facts and doc.id not in gapped \
                    and facts[doc.id]['runtime'] >= MIN_RUNTIME_SEC:
                history = [other for other in ordered
                           if windows[other.id][0] < windows[doc.id][0]
                           and windows[other.id][0] >= windows[doc.id][0] - timedelta(days=HISTORY_DAYS)
                           and other.id in facts and other.id not in gapped
                           and facts[other.id]['runtime'] >= MIN_RUNTIME_SEC]
                self._judge_doc(machine, doc, windows[doc.id], facts, history[-MAX_SAMPLES:], state)
            doc.insight_done = True

    @api.model
    def _machine_state(self, machine):
        Episode = self.env['mes.incident.episode'].sudo()
        open_episodes = {episode.incident_id.key: episode for episode in Episode.search([
            ('machine_id', '=', machine.id), ('state', '=', 'open')])}
        return {'open': open_episodes}

    @api.model
    def _doc_facts(self, machine, docs, windows, settled):
        if not docs:
            return {}
        breakdown = self.env['mes.oee.breakdown'].sudo()
        earliest = min(windows[doc.id][0] for doc in docs)
        excluded = breakdown._excluded_windows(machine, earliest, settled)
        ignored, _routine = self.env['mes.event']._insight_roles()
        runs, stops = {}, {}
        for row in self.env['mes.performance.running'].sudo().search_read(
                [('performance_id', 'in', docs.ids)], ['performance_id', 'start_time', 'end_time']):
            doc_id = row['performance_id'][0]
            runs.setdefault(doc_id, []).append((row['start_time'], row['end_time'] or windows[doc_id][1]))
        for row in self.env['mes.performance.alarm'].sudo().search_read(
                [('performance_id', 'in', docs.ids), ('loss_id', '!=', False)],
                ['performance_id', 'loss_id', 'start_time', 'end_time']):
            doc_id = row['performance_id'][0]
            if row['loss_id'][0] in ignored or not row['start_time']:
                continue
            stops.setdefault(doc_id, []).append(
                (row['loss_id'][0], row['start_time'], row['end_time'] or windows[doc_id][1]))
        production = machine.production_count_id.id
        waste, calculable = {}, {}
        for row in self.env['mes.performance.rejection'].sudo().search_read(
                [('performance_id', 'in', docs.ids), ('reason_id', '!=', False)],
                ['performance_id', 'reason_id', 'qty']):
            if row['reason_id'][0] == production:
                continue
            doc_waste = waste.setdefault(row['performance_id'][0], {})
            doc_waste[row['reason_id'][0]] = doc_waste.get(row['reason_id'][0], 0.0) + (row['qty'] or 0.0)
        calculable_ids = set(self.env['mes.counts'].sudo().search([('calculable', '=', True)]).ids)
        for doc_id, per_count in waste.items():
            calculable[doc_id] = sum(qty for count_id, qty in per_count.items() if count_id in calculable_ids)
        machine_waste, machine_good = {}, {}
        if 'mes.product.oee' in self.env:
            for row in self.env['mes.product.oee'].sudo().read_group(
                    [('performance_id', 'in', docs.ids), ('row_kind', '=', 'machine')],
                    ['waste_qty:sum', 'good_qty:sum'], ['performance_id'], lazy=False):
                machine_waste[row['performance_id'][0]] = row['waste_qty'] or 0.0
                machine_good[row['performance_id'][0]] = row['good_qty'] or 0.0
        facts = {}
        for doc in docs:
            window_start, window_end = windows[doc.id]
            runtime, per_event = slice_totals([(window_start, window_end)], window_start, window_end,
                                              runs.get(doc.id, []), stops.get(doc.id, []), excluded)
            unaccounted = None
            if doc.id in machine_waste:
                unaccounted = max(0.0, machine_waste[doc.id] - calculable.get(doc.id, 0.0))
            facts[doc.id] = {
                'runtime': runtime,
                'stops': per_event,
                'waste': {count_id: qty for count_id, qty in waste.get(doc.id, {}).items() if qty > 0},
                'unaccounted': unaccounted,
                'good': machine_good.get(doc.id),
                'machine_waste': machine_waste.get(doc.id),
            }
        return facts

    @api.model
    def _series_values(self, fact, kind, subject_id):
        hours = fact['runtime'] / 3600.0
        if kind == 'stop':
            count, seconds = fact['stops'].get(subject_id, (0, 0.0))
            return {
                'stops_per_hour': count / hours if hours else 0.0,
                'downtime_pct': seconds / fact['runtime'] * 100.0 if fact['runtime'] else 0.0,
            }
        if kind == 'waste':
            return {'rate': fact['waste'].get(subject_id, 0.0) / hours if hours else 0.0}
        if fact['unaccounted'] is None:
            return None
        return {'rate': fact['unaccounted'] / hours if hours else 0.0}

    @api.model
    def _doc_keys(self, fact):
        keys = {('stop', event_id) for event_id in fact['stops']}
        keys |= {('waste', count_id) for count_id in fact['waste']}
        if fact['unaccounted'] is not None:
            keys.add(('unaccounted', 0))
        return keys

    @api.model
    def _judge_doc(self, machine, doc, window, facts, history, state):
        company = machine.company_id or self.env.company
        limits = self._limits(company)
        _ignored, routine = self.env['mes.event']._insight_roles()
        routine_rate = company.mes_insight_routine_per_hour or 0.0
        fact = facts[doc.id]
        hours = fact['runtime'] / 3600.0
        floors = metric_floors(hours)
        keys = self._doc_keys(fact)
        for other in history:
            keys |= self._doc_keys(facts[other.id])
        for key_text in state['open']:
            kind, subject = key_text.split(':')
            keys.add((kind, int(subject)))
        for kind, subject_id in sorted(keys):
            key_text = incident_key(kind, subject_id)
            current = self._series_values(fact, kind, subject_id)
            if current is None:
                continue
            past = [values for values in (self._series_values(facts[other.id], kind, subject_id)
                                          for other in history) if values is not None]
            bases = {metric: baseline([values[metric] for values in past]) for metric in current}
            episode = state['open'].get(key_text)
            if episode and episode.baseline:
                bases = json.loads(episode.baseline)
            verdict = self._verdict(kind, current, bases, hours, floors, limits,
                                    routine_rate if kind == 'stop' and subject_id in routine else 0.0)
            self._apply_verdict(machine, doc, window, kind, subject_id, key_text, current, verdict,
                                bases[next(iter(bases))]['samples'], hours, state, company, bases,
                                history[-1] if history else None)

    @api.model
    def _verdict(self, kind, current, bases, hours, floors, limits, routine_rate=0.0):
        centers = {metric: bases[metric]['center'] for metric in current if metric in bases}
        if kind == 'stop':
            extra_stops = (current['stops_per_hour'] - centers['stops_per_hour']) * hours
            extra_minutes = (current['downtime_pct'] - centers.get('downtime_pct', 0.0)) / 100.0 * hours * 60.0
            frequent = current['stops_per_hour'] >= routine_rate
            material = extra_stops >= limits['stops'] and frequent
            saving = -extra_stops >= limits['stops']
            result = assess_against(current['stops_per_hour'], bases['stops_per_hour'], floors['stops_per_hour'],
                                    material, saving)
            return {'level': result[3], 'z': result[2], 'centers': centers, 'excess_minutes': extra_minutes,
                    'excess_stops': extra_stops, 'excess_pieces': 0.0}
        extra = (current['rate'] - centers['rate']) * hours
        result = assess_against(current['rate'], bases['rate'], floors['waste_per_hour'],
                                extra >= limits['pieces'], -extra >= limits['pieces'])
        return {'level': result[3], 'z': result[2], 'centers': centers, 'excess_minutes': 0.0,
                'excess_stops': 0.0, 'excess_pieces': extra}

    @api.model
    def _incident(self, machine, kind, subject_id, key_text):
        Incident = self.env['mes.incident'].sudo()
        incident = Incident.search([('machine_id', '=', machine.id), ('key', '=', key_text)], limit=1)
        if incident:
            return incident
        values = {'machine_id': machine.id, 'kind': kind, 'key': key_text}
        if kind == 'stop':
            values['loss_id'] = subject_id
        elif kind == 'waste':
            values['count_id'] = subject_id
        return Incident.create(values)

    @api.model
    def _apply_verdict(self, machine, doc, window, kind, subject_id, key_text, current, verdict, samples, hours,
                       state, company, bases, previous_doc=None):
        level = verdict['level']
        if level == 'insufficient':
            return
        episode = state['open'].get(key_text)
        if not episode and level == 'warning' and not self._was_bad(machine, key_text, previous_doc):
            incident = self._incident(machine, kind, subject_id, key_text)
            self._store_observation(machine, doc, window, incident, False, kind, current, verdict, samples, hours)
            return
        snapshot = {'bad': episode.bad_shifts, 'streak': episode.normal_streak, 'state': 'open'} if episode else None
        snapshot, transition = step_episode(snapshot, level, max(1, company.mes_insight_close_shifts or 3))
        if transition is None and level not in ('improved',):
            return
        incident = self._incident(machine, kind, subject_id, key_text)
        Episode = self.env['mes.incident.episode'].sudo()
        if transition == 'open':
            previous = Episode.search([('incident_id', '=', incident.id)], order='date_start desc', limit=1)
            first_doc, first_start = doc, window[0]
            if level == 'warning' and previous_doc:
                first_doc = previous_doc
                first_start = self.env['mes.anomaly.report'].sudo()._doc_window(previous_doc)[0]
            episode = Episode.create({
                'incident_id': incident.id,
                'sequence_no': (previous.sequence_no or 0) + 1,
                'date_start': first_start,
                'start_performance_id': first_doc.id,
                'baseline': json.dumps(bases),
                'previous_id': previous.id or False,
                'days_since_previous': round((window[0] - (previous.date_end or previous.date_start))
                                             .total_seconds() / 86400.0, 1) if previous else 0.0,
            })
            state['open'][key_text] = episode
            if first_doc != doc:
                self.env['mes.incident.observation'].sudo().search([
                    ('performance_id', '=', first_doc.id), ('incident_id', '=', incident.id)]).write(
                    {'episode_id': episode.id})
                snapshot = dict(snapshot, bad=2)
        if episode and transition in ('open', 'bad'):
            values = {'bad_shifts': snapshot['bad'], 'normal_streak': 0}
            if verdict['z'] >= (episode.peak_z or 0.0) or not episode.peak_performance_id:
                values.update(peak_z=round(verdict['z'], 2), peak_level=level, peak_performance_id=doc.id,
                              peak_excess=round(verdict['excess_minutes'] or verdict['excess_pieces'], 1))
            episode.write(values)
        elif episode and transition in ('normal', 'close'):
            values = {'normal_streak': snapshot['streak']}
            if snapshot['streak'] == 1:
                values['date_end'] = window[0]
            if transition == 'close':
                values.update(state='closed', closed_at=window[1])
                state['open'].pop(key_text, None)
            episode.write(values)
        self._store_observation(machine, doc, window, incident, episode if episode and transition else False,
                                kind, current, verdict, samples, hours)

    @api.model
    def _was_bad(self, machine, key_text, previous_doc):
        if not previous_doc:
            return False
        return bool(self.env['mes.incident.observation'].sudo().search_count([
            ('performance_id', '=', previous_doc.id), ('incident_id.key', '=', key_text),
            ('incident_id.machine_id', '=', machine.id), ('level', 'in', ('warning', 'critical', 'new'))]))

    @api.model
    def _store_observation(self, machine, doc, window, incident, episode, kind, current, verdict, samples, hours):
        centers = verdict['centers']
        level = verdict['level']
        self.env['mes.incident.observation'].sudo().create({
            'performance_id': doc.id,
            'machine_id': machine.id,
            'shift_id': doc.shift_id.id,
            'shift_date': doc.date,
            'window_start': window[0],
            'window_end': window[1],
            'incident_id': incident.id,
            'episode_id': episode.id if episode else False,
            'kind': kind,
            'runtime_hours': round(hours, 2),
            'sample_count': samples,
            'stops_per_hour': round(current.get('stops_per_hour', 0.0), 3),
            'stops_per_hour_base': round(centers.get('stops_per_hour', 0.0), 3),
            'downtime_pct': round(current.get('downtime_pct', 0.0), 2),
            'downtime_pct_base': round(centers.get('downtime_pct', 0.0), 2),
            'rate': round(current.get('rate', 0.0), 2),
            'rate_base': round(centers.get('rate', 0.0), 2),
            'excess_minutes': round(verdict['excess_minutes'], 1),
            'excess_stops': round(verdict['excess_stops'], 1),
            'excess_pieces': round(verdict['excess_pieces']),
            'z_score': round(verdict['z'], 2),
            'level': level,
        })
