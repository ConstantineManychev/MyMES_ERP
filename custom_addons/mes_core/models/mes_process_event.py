import logging
import math
import time as clock
from datetime import timedelta

import pytz

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError

_logger = logging.getLogger(__name__)

ANALYSIS_MODES = [
    ('none', 'Not Analysed'),
    ('level', 'Level: Refills And Jumps Up'),
    ('state', 'State: When And How Long A Value Held'),
    ('cycle', 'Cycle: Steps In A Fixed Order'),
]
EVENT_KINDS = [
    ('refill', 'Refill / Change'),
    ('interval', 'Value Held'),
    ('skip', 'Skipped Step'),
    ('reset', 'Restarted Before The Last Step'),
    ('back', 'Went Back'),
]
LEVEL_LOOKBACK_HOURS = 24
MAX_EVENTS_PER_PROCESS = 3000
RUN_SECONDS = 90
DOCS_PER_RUN = 60
DONE_DAYS = 7


def median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2.0


def level_events(points, jump, window_seconds, valid_min=None, valid_max=None):
    change = max(10.0, jump / 10.0)
    samples, gap = [], False
    for moment, value in points:
        if value is None or (valid_min is not None and value < valid_min) \
                or (valid_max is not None and value > valid_max):
            gap = bool(samples)
            continue
        samples.append((moment, value, gap))
        gap = False

    def settled(position):
        return median([item[1] for item in samples[position:position + 3]])

    events = []
    index, count, floor = 1, len(samples), 0
    while index < count:
        moment, value, after_gap = samples[index]
        if after_gap:
            before = median([item[1] for item in samples[max(floor, index - 3):index]])
            after = settled(index)
            if abs(after - before) >= change:
                events.append({'start': samples[index - 1][0], 'end': moment, 'before': before, 'after': after})
                floor = index
                index += 1
                continue
        low = index - 1
        back = index - 1
        while back >= floor and (moment - samples[back][0]).total_seconds() <= window_seconds:
            if samples[back][1] < samples[low][1]:
                low = back
            back -= 1
        if value - samples[low][1] >= jump and settled(index) - samples[low][1] >= jump:
            before = median([item[1] for item in samples[max(floor, low - 2):low + 1]])
            events.append({'start': samples[low][0], 'end': moment, 'before': before, 'after': settled(index)})
            floor = index
        index += 1
    merged = []
    for event in events:
        if merged and (event['start'] - merged[-1]['end']).total_seconds() <= window_seconds:
            merged[-1].update(end=event['end'], after=event['after'])
        else:
            merged.append(dict(event))
    return merged


def state_intervals(points, wanted, window_start, window_end):
    intervals = []
    for position, (moment, label) in enumerate(points):
        following = points[position + 1][0] if position + 1 < len(points) else window_end
        start, end = max(moment, window_start), min(following, window_end)
        if end <= start or label is None:
            continue
        if intervals and intervals[-1]['value'] == label and intervals[-1]['end'] == start:
            intervals[-1]['end'] = end
            continue
        intervals.append({'start': start, 'end': end, 'value': label})
    if wanted:
        intervals = [item for item in intervals if item['value'].lower() in wanted]
    return intervals


def cycle_events(points, first, last):
    events = []
    previous = None
    for moment, value in points:
        if value is None:
            continue
        step = int(round(value))
        if step < first or step > last:
            continue
        if previous is None or step == previous:
            previous = step
            continue
        expected = first if previous == last else previous + 1
        if step != expected:
            if step == first:
                events.append({'kind': 'reset', 'at': moment, 'before': previous, 'after': step,
                               'detail': 'Restarted after %s' % previous})
            elif step > expected or (previous == last and step > first):
                start = expected if step > expected else first
                skipped = ', '.join(str(item) for item in range(start, step))
                events.append({'kind': 'skip', 'at': moment, 'before': previous, 'after': step,
                               'detail': 'Skipped %s' % skipped})
            else:
                events.append({'kind': 'back', 'at': moment, 'before': previous, 'after': step,
                               'detail': 'Back from %s to %s' % (previous, step)})
        previous = step
    return events


def label_of(number, text):
    if text not in (None, ''):
        return str(text).strip()
    if number is None:
        return None
    return str(int(number)) if float(number).is_integer() else ('%g' % number)


class MesProcess(models.Model):
    _inherit = 'mes.process'

    analysis_mode = fields.Selection(
        ANALYSIS_MODES, string='Analysis', default='none', required=True,
        help="Level: a value that falls slowly and jumps up when something is refilled, such as a bobbin radius. "
             "State: a sensor, flag or text value; records when and for how long it held a value. "
             "Cycle: a value that must step through a fixed order, such as the row being filled; records skipped "
             "steps and restarts.")
    analysis_jump = fields.Float(
        string='Jump Up Of At Least', default=50.0,
        help="Level: a rise of at least this much within the time below counts as a refill.")
    analysis_window_min = fields.Integer(string='Within (min)', default=10)
    analysis_valid_min = fields.Float(string='Ignore Values Below',
                                      help="Level: readings below this, for example 0 while no bobbin is mounted, "
                                           "are ignored.")
    analysis_valid_max = fields.Float(string='Ignore Values Above')
    analysis_use_valid_min = fields.Boolean(string='Use Lower Limit')
    analysis_use_valid_max = fields.Boolean(string='Use Upper Limit')
    analysis_measure = fields.Selection(
        [('radius', 'Radius'), ('diameter', 'Diameter')], string='Value Is', default='radius',
        help="Level: whether the value is the radius or the diameter of the bobbin; used for the length in metres.")
    analysis_thickness = fields.Float(
        string='Material Thickness (mm)', digits=(16, 4),
        help="Level with a radius or diameter in mm: with the thickness the length left on the bobbin and the "
             "length used are shown in metres.")
    analysis_core = fields.Float(string='Empty Core (mm)',
                                 help="Level: the radius or diameter of the empty core, in the same measure as the "
                                      "value; the length left is counted down to it.")
    analysis_values = fields.Char(
        string='Only These Values',
        help="State: comma-separated values to record, for example 1 or White. Empty records every value.")
    analysis_first = fields.Integer(string='First Step', default=1)
    analysis_last = fields.Integer(string='Last Step', default=4)

    @api.constrains('analysis_mode', 'analysis_jump', 'analysis_first', 'analysis_last')
    def _check_analysis(self):
        for process in self:
            if process.analysis_mode == 'level' and process.analysis_jump <= 0:
                raise ValidationError(_("The jump up of %s must be above zero.", process.name))
            if process.analysis_mode == 'cycle' and process.analysis_last <= process.analysis_first:
                raise ValidationError(_("The last step of %s must be above the first step.", process.name))


class MesProcessEvent(models.Model):
    _name = 'mes.process.event'
    _description = 'Process Event'
    _order = 'start_time desc, id desc'

    performance_id = fields.Many2one('mes.machine.performance', string='Shift Report', required=True,
                                     ondelete='cascade', index=True)
    machine_id = fields.Many2one(related='performance_id.machine_id', store=True, string='Machine', index=True)
    company_id = fields.Many2one(related='performance_id.machine_id.company_id', store=True, string='Company')
    date = fields.Date(related='performance_id.date', store=True, string='Date')
    shift_id = fields.Many2one(related='performance_id.shift_id', store=True, string='Shift')
    process_id = fields.Many2one('mes.process', string='Process', required=True, index=True, ondelete='cascade')
    kind = fields.Selection(EVENT_KINDS, string='Event', required=True, index=True)
    start_time = fields.Datetime(string='Start', required=True, index=True)
    end_time = fields.Datetime(string='End')
    duration = fields.Float(string='Duration (min)', digits=(16, 1), group_operator='sum')
    value_before = fields.Float(string='Before', group_operator='avg',
                                help="Refill: the value left when it was changed. Cycle: the step before.")
    value_after = fields.Float(string='After', group_operator='avg',
                               help="Refill: the value after the change. Cycle: the step reached.")
    value_text = fields.Char(string='Value')
    used = fields.Float(string='Used Since Last Refill', group_operator='sum')
    left_length = fields.Float(string='Length Left (m)', group_operator='sum')
    used_length = fields.Float(string='Length Used (m)', group_operator='sum')

    @api.model
    def _cron_analyse(self):
        started = clock.monotonic()
        Doc = self.env['mes.machine.performance']
        machines = self.env['mrp.workcenter'].search([('machine_settings_id', '!=', False)]).filtered(
            lambda machine: machine.machine_settings_id.process_tag_ids.filtered(
                lambda signal: signal.active and signal.process_id.analysis_mode != 'none'))
        if not machines:
            return
        docs = Doc.search([('machine_id', 'in', machines.ids), ('state', '=', 'draft')])
        docs |= Doc.search([('machine_id', 'in', machines.ids), ('state', '=', 'done'),
                            ('process_events_done', '=', False),
                            ('date', '>=', fields.Date.context_today(self) - timedelta(days=DONE_DAYS))],
                           order='date desc', limit=DOCS_PER_RUN)
        docs |= Doc.search([('machine_id', 'in', machines.ids), ('process_events_requested', '=', True)],
                           order='date desc', limit=DOCS_PER_RUN)
        for doc in docs:
            if clock.monotonic() - started > RUN_SECONDS:
                break
            try:
                with self.env.cr.savepoint():
                    self._analyse_doc(doc)
            except Exception:
                _logger.exception("Process events failed for %s", doc.display_name)
                self._mark_doc(doc)
            self.env.cr.commit()
        waiting = Doc.search_count([('machine_id', 'in', machines.ids), ('process_events_requested', '=', True)])
        waiting += Doc.search_count([('machine_id', 'in', machines.ids), ('state', '=', 'done'),
                                     ('process_events_done', '=', False),
                                     ('date', '>=', fields.Date.context_today(self) - timedelta(days=DONE_DAYS))])
        if waiting:
            self.env.ref('mes_core.ir_cron_process_events')._trigger(fields.Datetime.now() + timedelta(minutes=1))

    @api.model
    def _analyse_doc(self, doc):
        machine_settings = doc.machine_id.machine_settings_id
        start_local, end_local = doc._get_local_shift_times()
        now_local = doc._local_now()
        end_local = min(end_local, now_local)
        values = []
        if end_local > start_local:
            for signal in machine_settings.process_tag_ids.filtered(
                    lambda item: item.active and item.process_id.analysis_mode != 'none'):
                values += self._process_values(doc, machine_settings, signal.process_id, signal.tag_name,
                                               start_local, end_local)
        self.search([('performance_id', '=', doc.id)]).unlink()
        self.create(values)
        self._mark_doc(doc)

    @api.model
    def _mark_doc(self, doc):
        flags = {}
        if doc.process_events_done != (doc.state == 'done'):
            flags['process_events_done'] = doc.state == 'done'
        if doc.process_events_requested:
            flags['process_events_requested'] = False
        if not flags:
            return
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute("SELECT id FROM mes_machine_performance WHERE id = %s FOR UPDATE NOWAIT",
                                    [doc.id])
                doc.write(flags)
        except Exception as error:
            _logger.info("Process events: %s is busy, its flags are set on the next run (%s)",
                         doc.display_name, error)

    @api.model
    def _points(self, machine_settings, tag_name, start_local, end_local, text=False):
        column = 'value_str' if text else 'value'
        query = """
            SELECT time, value, value_str FROM (
                (SELECT time, value, value_str FROM telemetry_process
                  WHERE machine_name = %(machine)s AND tag_name = %(tag)s AND time < %(start)s
                    AND {column} IS NOT NULL
                  ORDER BY time DESC LIMIT 1)
                UNION ALL
                (SELECT time, value, value_str FROM telemetry_process
                  WHERE machine_name = %(machine)s AND tag_name = %(tag)s AND time >= %(start)s
                    AND time <= %(end)s AND {column} IS NOT NULL
                  ORDER BY time ASC)
            ) points ORDER BY time ASC
        """.format(column=column)
        with self.env['mes.timescale.base']._connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(query, {'machine': machine_settings.name, 'tag': tag_name,
                                       'start': start_local, 'end': end_local})
                rows = cursor.fetchall()
        return [(moment.replace(tzinfo=None), None if number is None else float(number), word)
                for moment, number, word in rows]

    @api.model
    def _process_values(self, doc, machine_settings, process, tag_name, start_local, end_local):
        mode = process.analysis_mode
        to_utc = doc._get_utc_time
        base = {'performance_id': doc.id, 'process_id': process.id}
        values = []
        if mode == 'level':
            lookback = start_local - timedelta(hours=LEVEL_LOOKBACK_HOURS)
            points = self._points(machine_settings, tag_name, lookback, end_local)
            events = level_events([(moment, number) for moment, number, _word in points], process.analysis_jump,
                                  (process.analysis_window_min or 10) * 60,
                                  process.analysis_valid_min if process.analysis_use_valid_min else None,
                                  process.analysis_valid_max if process.analysis_use_valid_max else None)
            previous = None
            for event in events:
                if start_local <= event['start'] < end_local:
                    row = dict(base, kind='refill', start_time=to_utc(event['start']), end_time=to_utc(event['end']),
                               duration=round((event['end'] - event['start']).total_seconds() / 60.0, 1),
                               value_before=round(event['before'], 2), value_after=round(event['after'], 2))
                    if previous:
                        row['used'] = max(0.0, previous['after'] - event['before'])
                    row.update(self._lengths(process, event, previous))
                    values.append(row)
                previous = event
        elif mode == 'state':
            points = self._points(machine_settings, tag_name, start_local, end_local, text=True) or \
                self._points(machine_settings, tag_name, start_local, end_local)
            wanted = {item.strip().lower() for item in (process.analysis_values or '').split(',') if item.strip()}
            labelled = [(moment, label_of(number, word)) for moment, number, word in points]
            for item in state_intervals(labelled, wanted, start_local, end_local):
                values.append(dict(base, kind='interval', start_time=to_utc(item['start']),
                                   end_time=to_utc(item['end']), value_text=item['value'],
                                   duration=round((item['end'] - item['start']).total_seconds() / 60.0, 1)))
        elif mode == 'cycle':
            points = self._points(machine_settings, tag_name, start_local, end_local)
            for event in cycle_events([(moment, number) for moment, number, _word in points],
                                      process.analysis_first, process.analysis_last):
                if event['at'] >= start_local:
                    values.append(dict(base, kind=event['kind'], start_time=to_utc(event['at']),
                                       end_time=to_utc(event['at']), value_before=event['before'],
                                       value_after=event['after'], value_text=event['detail']))
        return values[:MAX_EVENTS_PER_PROCESS]

    @api.model
    def _lengths(self, process, event, previous):
        thickness = process.analysis_thickness
        if thickness <= 0:
            return {}
        half = 0.5 if process.analysis_measure == 'diameter' else 1.0
        core = max(process.analysis_core, 0.0) * half
        before = event['before'] * half
        left = max(0.0, before ** 2 - core ** 2)
        result = {'left_length': math.pi * left / thickness / 1000.0}
        if previous:
            used = max(0.0, (previous['after'] * half) ** 2 - before ** 2)
            result['used_length'] = math.pi * used / thickness / 1000.0
        return result


class MesMachinePerformance(models.Model):
    _inherit = 'mes.machine.performance'

    process_event_ids = fields.One2many('mes.process.event', 'performance_id', string='Process Events')
    process_events_done = fields.Boolean(string='Process Events Built', copy=False)
    process_events_requested = fields.Boolean(string='Process Events Requested', copy=False)

    def _local_now(self):
        self.ensure_one()
        tz = pytz.timezone(self.machine_id.company_id.tz or 'UTC')
        return pytz.utc.localize(fields.Datetime.now()).astimezone(tz).replace(tzinfo=None)


class MesProcessEventRebuild(models.TransientModel):
    _name = 'mes.process.event.rebuild'
    _description = 'Build Process Events Again'

    date_from = fields.Date(string='From', required=True,
                            default=lambda self: fields.Date.context_today(self) - timedelta(days=7))
    date_to = fields.Date(string='To', required=True, default=fields.Date.context_today)
    machine_ids = fields.Many2many('mrp.workcenter', string='Machines',
                                   domain="[('machine_settings_id', '!=', False)]",
                                   help="Empty means every machine.")

    def action_rebuild(self):
        self.ensure_one()
        domain = [('date', '>=', self.date_from), ('date', '<=', self.date_to)]
        if self.machine_ids:
            domain.append(('machine_id', 'in', self.machine_ids.ids))
        docs = self.env['mes.machine.performance'].search(domain)
        docs.write({'process_events_requested': True})
        self.env.ref('mes_core.ir_cron_process_events')._trigger()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'type': 'success', 'title': _("Process Events"),
                       'message': _("%s shift reports are queued; the events appear within a few minutes.",
                                    len(docs)),
                       'next': {'type': 'ir.actions.act_window_close'}},
        }
