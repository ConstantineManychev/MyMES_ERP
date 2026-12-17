from odoo import models, fields, api, _

from ..models.mes_timeline import piece_overlaps, seconds_by_key


def collect_stop_stats(rows, pieces, now, counted):
    stats = {}
    if not pieces:
        return stats
    starts = [piece[0] for piece in pieces]
    for row in rows:
        for dims, seconds in piece_overlaps(pieces, starts, row['start_time'], row['end_time'] or now):
            key = (row['loss_id'][0], (row['comment'] or '').strip(), dims)
            data = stats.setdefault(key, {'freq': 0, 'dur': 0.0})
            data['dur'] += seconds
            if row['id'] not in counted:
                counted.add(row['id'])
                data['freq'] += 1
    return stats


def stop_measures(frequency, minutes, run_hours):
    return {
        'freq_per_hour': frequency / run_hours if run_hours > 0 else 0.0,
        'time_per_hour': minutes / run_hours if run_hours > 0 else 0.0,
        'avg_time_per_stop': minutes / frequency if frequency > 0 else 0.0,
    }


class MesAlarmReportWizard(models.TransientModel):
    _name = 'mes.alarm.report.wizard'
    _inherit = 'mes.report.base.wizard'
    _description = 'Alarms SKD Wizard'

    event_filter_type = fields.Selection([
        ('in', 'In List'),
        ('not_in', 'Not in List')
    ], string="Event Condition", default='in', required=True)
    event_ids = fields.Many2many('mes.event', string="Events")

    row_by_event = fields.Boolean("Alarm / Event (Rows)", default=True)
    col_by_event = fields.Boolean("Alarm / Event (Columns)", default=False)
    row_by_comment = fields.Boolean("Comment (Rows)", default=False)
    col_by_comment = fields.Boolean("Comment (Columns)", default=False)

    show_frequency = fields.Boolean("Frequency (Count)", default=True)
    show_freq_per_hour = fields.Boolean("Frequency per Hour Run", default=True)
    show_total_time = fields.Boolean("Total Duration (min)", default=False)
    show_avg_time_per_stop = fields.Boolean("Avg Duration per Stop (min)", default=False)
    show_time_per_hour = fields.Boolean("Duration per Hour Run", default=False)

    @api.model
    def _get_limit_by_options(self):
        return [
            ('frequency', 'Frequency'),
            ('freq_per_hour', 'Frequency / Hour'),
            ('total_time', 'Total Time'),
            ('avg_time_per_stop', 'Avg Time / Stop'),
            ('time_per_hour', 'Time / Hour')
        ]

    def _comment_key(self, comment):
        text = (comment or '').strip()
        return text if text else _('No comment')

    def _limit_score(self, sums, run_hours):
        if self.limit_by in ('frequency', 'total_time'):
            return sums[self.limit_by]
        return stop_measures(sums['frequency'], sums['total_time'], run_hours)[self.limit_by]

    def _event_label_parts(self, event, comment_label, axis):
        prefix = 'row' if axis == 'row' else 'col'
        parts = self._structure_label_parts(self._structure_labels(event), axis)
        if getattr(self, f'{prefix}_by_event'):
            parts.append(event.name)
        if getattr(self, f'{prefix}_by_comment'):
            parts.append(comment_label)
        return parts

    def _technician_intervals(self, workcenter, start, end, now_utc):
        rows = self.env['mes.task.work.interval'].sudo().search_read([
            ('machine_id', '=', workcenter.id),
            ('start_time', '<', end),
            '|', ('end_time', '=', False), ('end_time', '>', start),
        ], ['start_time', 'end_time'])
        return self._merge_intervals([(row['start_time'], row['end_time'] or now_utc) for row in rows
                                      if row['start_time'] and (row['end_time'] or now_utc) > row['start_time']])

    def _stop_time(self, working, technician):
        if not technician:
            return working
        return [gap for span_start, span_end in working
                for gap in self._uncovered(span_start, span_end, self._intersect(technician, span_start, span_end))]

    def _collect_machine(self, machine, workcenter, now_utc, facts, runtimes):
        tz_name = workcenter.company_id.tz or 'UTC'
        shifts = self.env['mes.shift'].search([('company_id', '=', workcenter.company_id.id)], order='start_hour asc')
        periods_dict = self._get_logical_periods(self.start_datetime, self.end_datetime, shifts, tz_name)
        periods = sorted(((p_name, self._working_intervals(machine, workcenter, blocks))
                          for p_name, blocks in periods_dict.items() if blocks),
                         key=lambda item: item[1][0][0] if item[1] else now_utc)
        all_working = [span for _p, working in periods for span in working]
        if not all_working:
            return
        range_start = min(span[0] for span in all_working)
        range_end = max(span[1] for span in all_working)

        alarms = self.env['mes.performance.alarm'].search_read([
            ('performance_id.machine_id', '=', workcenter.id),
            ('loss_id', '!=', False),
            ('start_time', '<', range_end),
            '|', ('end_time', '=', False), ('end_time', '>', range_start),
        ], ['loss_id', 'comment', 'start_time', 'end_time'], order='start_time')
        alarms = [row for row in alarms
                  if self._is_item_allowed(row['loss_id'][0], self.event_ids.ids, self.event_filter_type)]
        _docs, doc_windows = self._report_docs(workcenter, range_start, range_end)
        segments = self._report_segments(workcenter, range_start, range_end, doc_windows)
        running = self._running_intervals(workcenter, range_start, range_end)
        technician = self._technician_intervals(workcenter, range_start, range_end, now_utc)
        counted = set()

        for p_name, working in periods:
            if not working:
                continue
            pieces = self._slice_pieces(segments, working)
            for key, seconds in seconds_by_key(running, pieces).items():
                slice_id = (machine.id, p_name, key)
                runtimes[slice_id] = runtimes.get(slice_id, 0.0) + seconds / 3600.0
            stop_pieces = self._slice_pieces(segments, self._stop_time(working, technician)) if technician else pieces
            for (loss_id, comment, key), data in collect_stop_stats(alarms, stop_pieces, now_utc, counted).items():
                fact_id = (machine.id, p_name, key, loss_id, comment)
                entry = facts.setdefault(fact_id, {'frequency': 0, 'seconds': 0.0})
                entry['frequency'] += data['freq']
                entry['seconds'] += data['dur']

    def action_generate_report(self):
        Line = self.env['mes.alarm.report.line']
        Line.search([('user_id', '=', self.env.user.id)]).unlink()

        machines = self._get_filtered_machines()
        if not machines: return

        now_utc = fields.Datetime.now()
        facts = {}
        runtimes = {}
        places = {}
        for machine in machines:
            workcenter = self.env['mrp.workcenter'].search([('machine_settings_id', '=', machine.id)], limit=1)
            if not workcenter: continue
            places[machine.id] = (machine, workcenter)
            self._collect_machine(machine, workcenter, now_utc, facts, runtimes)

        names = self._slice_names({key for (_m, _p, key) in runtimes} | {fact[2] for fact in facts})
        events = {event.id: event for event in self.env['mes.event'].browse(list({fact[3] for fact in facts}))}

        runtime_rows = []
        for (m_id, p_name, key), run_hours in runtimes.items():
            machine, workcenter = places[m_id]
            runtime_rows.append(dict(
                self._slice_values(machine, workcenter, p_name, key, names),
                **self._shared_labels(machine.name, p_name, key, names),
                row_kind='runtime',
                run_hours=run_hours,
            ))

        fact_rows = []
        for (m_id, p_name, key, loss_id, comment), data in facts.items():
            comment_label = self._comment_key(comment)
            minutes = data['seconds'] / 60.0
            if data['frequency'] <= 0 and minutes <= 0:
                continue
            machine, workcenter = places[m_id]
            event = events[loss_id]
            run_hours = runtimes.get((m_id, p_name, key), 0.0)
            row_head = self._slice_label_parts(machine.name, key, names, 'row')
            col_head = self._slice_label_parts(machine.name, key, names, 'col')
            fact_rows.append(dict(
                self._slice_values(machine, workcenter, p_name, key, names),
                **self._shared_labels(machine.name, p_name, key, names),
                **stop_measures(data['frequency'], minutes, run_hours),
                row_kind='fact',
                event_id=event.id,
                comment=comment or False,
                frequency=data['frequency'],
                total_time=minutes,
                row_group_label=self._join_label(row_head + self._event_label_parts(event, comment_label, 'row'),
                                                 p_name, 'row'),
                col_group_label=self._join_label(col_head + self._event_label_parts(event, comment_label, 'col'),
                                                 p_name, 'col'),
            ))

        fact_rows = self._limit_fact_rows(fact_rows, runtime_rows, ('frequency', 'total_time'))
        Line._insert_rows(runtime_rows + fact_rows)

        measures = [m for m, show in [
            ('frequency', self.show_frequency), ('freq_per_hour', self.show_freq_per_hour),
            ('total_time', self.show_total_time), ('avg_time_per_stop', self.show_avg_time_per_stop),
            ('time_per_hour', self.show_time_per_hour)
        ] if show] or ['frequency']

        return {
            'name': 'Alarms Matrix',
            'type': 'ir.actions.act_window',
            'res_model': 'mes.alarm.report.line',
            'view_mode': 'pivot,graph,tree',
            'domain': [('user_id', '=', self.env.user.id), ('row_kind', '=', 'fact')],
            'context': self._build_skd_context(measures)
        }


class MesAlarmReportLine(models.Model):
    _name = 'mes.alarm.report.line'
    _inherit = ['mes.report.line.mixin']
    _description = 'Alarm Report Matrix Line'
    _sum_fields = ('frequency', 'total_time')
    _rate_fields = ('freq_per_hour', 'time_per_hour', 'avg_time_per_stop')

    event_id = fields.Many2one('mes.event', string="Event/Alarm")
    event_parent_id = fields.Many2one(related='event_id.parent_id', store=True, string="Event Group")
    event_stream_id = fields.Many2one(related='event_id.stream_id', store=True, string="Stream")
    event_part_id = fields.Many2one(related='event_id.part_id', store=True, string="Part")
    event_piece_id = fields.Many2one(related='event_id.piece_id', store=True, string="Piece")
    event_is_manual_stop = fields.Boolean(related='event_id.is_manual_stop', store=True, string="Manual Stop")
    comment = fields.Char(string="Comment")

    frequency = fields.Integer(string="Frequency", group_operator="sum")
    freq_per_hour = fields.Float(string="Freq per Hour", group_operator="sum")
    total_time = fields.Float(string="Total Duration (min)", group_operator="sum")
    avg_time_per_stop = fields.Float(string="Avg Duration per Stop", group_operator="sum")
    time_per_hour = fields.Float(string="Duration per Hour", group_operator="sum")

    @api.model
    def _cell_measures(self, sums, run_hours):
        return dict(stop_measures(sums['frequency'], sums['total_time'], run_hours), run_hours=run_hours)
