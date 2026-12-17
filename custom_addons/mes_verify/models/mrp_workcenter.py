import pytz

from odoo import _, api, fields, models

VERIFY_GROUP = 'mes_verify.group_mes_verify'
PACKING_FIELDS = ('current_packed', 'current_packed_outers', 'current_packing_unsized', 'current_packing_waste',
                  'current_packing_waste_pct', 'current_packed_oee')


class MrpWorkcenter(models.Model):
    _inherit = 'mrp.workcenter'

    verify_line_code = fields.Char(
        string='Verify Line ID',
        help="The line's ID in VerifySystem (for example 219) or its exact name (for example Abellio Dublin 1). "
             "Configuration > VerifySystem > Lines lists them.")
    verify_line_ids = fields.One2many('mes.verify.line', 'workcenter_id', string='Verify Lines')
    current_packed = fields.Float(string='Packed', digits=(16, 0), readonly=True, default=0.0,
                                  help="Cones in the outers Verify recorded on this machine in the current shift.")
    current_packed_outers = fields.Integer(string='Packed Outers', readonly=True, default=0)
    current_packing_unsized = fields.Integer(
        string='Outers Without Cone Count', readonly=True, default=0,
        help="Packed outers whose product has no Cones Per Outer; they are not in Packed.")
    current_packing_waste = fields.Float(string='Packing Waste', digits=(16, 0), readonly=True, default=0.0,
                                         help="Produced by the machine minus packed, current shift.")
    current_packing_waste_pct = fields.Float(string='Packing Waste (%)', digits=(16, 1), readonly=True,
                                             default=0.0)
    current_packed_oee = fields.Float(string='Packed OEE (%)', digits=(16, 1), readonly=True, default=0.0,
                                      help="Packed cones against the ideal capacity over the planned time.")
    current_packed_per_hour = fields.Float(string='Packed/h Runtime', digits=(16, 0), readonly=True, default=0.0)
    current_packed_per_planned_hour = fields.Float(string='Packed/h Planned', digits=(16, 0), readonly=True,
                                                   default=0.0)
    current_top_packing_defect = fields.Char(string='Top Packing Defect', readonly=True,
                                             help="The defect with the most cones rejected at packing in the "
                                                  "current shift.")

    def cron_update_realtime_metrics(self):
        result = super().cron_update_realtime_metrics()
        self.search([('verify_line_ids', '!=', False)])._refresh_packing()
        return result

    def action_force_metrics_update(self):
        result = super().action_force_metrics_update()
        self.filtered('verify_line_ids')._refresh_packing()
        return result

    def _shift_windows(self):
        self.ensure_one()
        start_local, end_local = self.env['mes.shift'].get_current_shift_window(self)
        if not start_local or not self.machine_settings_id:
            return None
        zone = pytz.timezone(self.company_id.tz or 'UTC')
        now = fields.Datetime.now()
        start = zone.localize(start_local, is_dst=False).astimezone(pytz.utc).replace(tzinfo=None)
        end = min(zone.localize(end_local, is_dst=False).astimezone(pytz.utc).replace(tzinfo=None), now)
        intervals, plan_sec = self.machine_settings_id._get_planned_working_intervals(start, end, self)
        return {'start': start, 'end': end, 'intervals': intervals, 'plan_sec': plan_sec}

    def _kiosk_defect_activity(self, defects, user):
        result = super()._kiosk_defect_activity(defects, user)
        if not defects or not user.has_group(VERIFY_GROUP):
            return result
        shift = self.sudo()._shift_windows()
        if not shift:
            return result
        Packing = self.env['mes.packing'].sudo()
        shown = set(defects.ids)
        rows = [row for row in Packing._defect_rows([(self.id, self.id, shift['start'], shift['end'])])
                if row['found'] and row['in_catalog'] and int(row['defect'][1:]) in shown]
        totals = {}
        for row in rows:
            node = self.env['mes.defect'].sudo().browse(int(row['defect'][1:]))
            while node:
                if node.id in shown:
                    moments = totals.setdefault(node.id, {})
                    moments[row['moment']] = moments.get(row['moment'], 0) + row['found']
                node = node.parent_id
        zone = pytz.timezone(self.company_id.tz or 'UTC')
        for defect_id, moments in totals.items():
            moment = max(moments)
            result[defect_id] = {'time': pytz.utc.localize(moment).astimezone(zone).strftime('%H:%M'),
                                 'found': moments[moment]}
        return result

    def _current_packing(self):
        Packing = self.env['mes.packing']
        shifts = {workcenter.id: workcenter._shift_windows() for workcenter in self}
        windows = [(workcenter.id, workcenter.id, start, end)
                   for workcenter in self if shifts[workcenter.id]
                   for start, end in shifts[workcenter.id]['intervals']]
        packed = Packing._packed(windows)
        empty = {'outers': 0, 'cones': 0.0, 'unsized': 0}
        figures = {}
        for workcenter in self:
            shift = shifts[workcenter.id]
            figures[workcenter.id] = Packing._figures(
                workcenter, workcenter.current_produced if shift else 0.0, packed.get(workcenter.id, empty),
                shift['plan_sec'] if shift else 0.0)
        return figures, shifts, windows

    def _runtime_seconds(self):
        self.ensure_one()
        try:
            hours, minutes, seconds = (int(part) for part in (self.current_runtime_formatted or '').split(':'))
        except ValueError:
            return 0
        return hours * 3600 + minutes * 60 + seconds

    def _refresh_packing(self):
        if not self:
            return
        figures, shifts, windows = self.sudo()._current_packing()
        Packing = self.env['mes.packing'].sudo()
        rows = Packing._defect_rows(windows)
        for workcenter in self.sudo():
            data = figures[workcenter.id]
            shift = shifts[workcenter.id]
            run_hours = workcenter._runtime_seconds() / 3600.0
            plan_hours = (shift['plan_sec'] if shift else 0.0) / 3600.0
            values = {
                'current_packed': data['packed'],
                'current_packed_outers': data['packed_outers'],
                'current_packing_unsized': data['unsized'],
                'current_packing_waste': data['waste'],
                'current_packing_waste_pct': round(data['waste_pct'], 1),
                'current_packed_oee': round(data['packed_oee'], 1),
                'current_packed_per_hour': round(data['packed'] / run_hours) if run_hours > 0 else 0.0,
                'current_packed_per_planned_hour': round(data['packed'] / plan_hours) if plan_hours > 0 else 0.0,
                'current_top_packing_defect': Packing._top_defect(
                    [row for row in rows if row['key'] == workcenter.id]),
            }
            changed = {name: value for name, value in values.items() if workcenter[name] != value}
            if changed:
                workcenter.write(changed)

    def action_open_packing_waste(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.client',
            'tag': 'mes_verify.packing_waste_popup',
            'name': _("Packing Waste: %s", self.name),
            'target': 'new',
            'params': {'workcenter_id': self.id},
            'context': {'dialog_size': 'large'},
        }

    def get_packing_breakdown(self):
        workcenter = self._readable_for_popup()
        if not self.env.user.has_group(VERIFY_GROUP) or not workcenter.verify_line_ids:
            return {'ok': False, 'error': _("This machine is not linked to a VerifySystem line.")}
        return workcenter._packing_breakdown()

    def _packing_breakdown(self):
        workcenter = self.sudo()
        workcenter.ensure_one()
        figures, shifts, windows = workcenter._current_packing()
        data = figures[workcenter.id]
        Packing = self.env['mes.packing']
        defects = Packing._defect_totals(Packing._defect_rows(windows))
        rejected = sum(entry['rejected'] for entry in defects)
        labels = Packing._severity_labels()
        shift = shifts[workcenter.id]
        zone = pytz.timezone(workcenter.company_id.tz or 'UTC')
        return {
            'ok': True,
            'machine': workcenter.name,
            'since': pytz.utc.localize(shift['start']).astimezone(zone).strftime('%d/%m %H:%M') if shift else '',
            'produced': workcenter.current_produced,
            'packed': data['packed'],
            'packed_outers': data['packed_outers'],
            'unsized': data['unsized'],
            'waste': data['waste'],
            'waste_pct': data['waste_pct'],
            'rejected': rejected,
            'not_accounted': max(data['waste'] - rejected, 0.0),
            'defects': [dict(entry, severity_label=labels.get(entry['severity'], '')) for entry in defects],
        }

    def _planned_packing_windows(self, start_local, end_local):
        workcenter = self.sudo()
        workcenter.ensure_one()
        if not start_local or not workcenter.machine_settings_id:
            return [], 0.0
        zone = pytz.timezone(workcenter.company_id.tz or 'UTC')
        start = zone.localize(start_local, is_dst=False).astimezone(pytz.utc).replace(tzinfo=None)
        end = min(zone.localize(end_local, is_dst=False).astimezone(pytz.utc).replace(tzinfo=None),
                  fields.Datetime.now())
        if end <= start:
            return [], 0.0
        intervals, plan_sec = workcenter.machine_settings_id._get_planned_working_intervals(start, end, workcenter)
        windows = [(workcenter.id, workcenter.id, window_start, window_end) for window_start, window_end in intervals]
        return windows, plan_sec / 3600.0

    def _packing_defect_comparison(self):
        workcenter = self.sudo()
        workcenter.ensure_one()
        Shift = self.env['mes.shift'].sudo()
        current = workcenter._planned_packing_windows(*Shift.get_current_shift_window(workcenter))
        previous = workcenter._planned_packing_windows(*Shift.get_previous_worked_shift_window(workcenter))
        return {
            'ok': True,
            'kind': 'packing',
            'previous_hours': round(previous[1], 2),
            'current_hours': round(current[1], 2),
            'rows': self.env['mes.packing'].sudo()._defect_comparison(
                workcenter, {'previous': previous, 'current': current}),
        }

    def _previous_shift_packing(self, start_local, end_local, produced, runtime_hours, planned_hours):
        workcenter = self.sudo()
        workcenter.ensure_one()
        windows, plan_hours = workcenter._planned_packing_windows(start_local, end_local)
        Packing = self.env['mes.packing'].sudo()
        packed = Packing._packed(windows).get(workcenter.id, {'outers': 0, 'cones': 0.0, 'unsized': 0})
        figures = Packing._figures(workcenter, produced, packed, plan_hours * 3600.0)
        return {
            'packed': figures['packed'],
            'packed_oee': round(figures['packed_oee'], 1),
            'packing_waste_pct': round(figures['waste_pct'], 1),
            'packed_per_hour': round(figures['packed'] / runtime_hours, 1) if runtime_hours > 0 else 0.0,
            'packed_per_planned_hour': round(figures['packed'] / planned_hours, 1) if planned_hours > 0 else 0.0,
        }

    def _build_chart_payload(self, wc, s_loc, calc_e_loc, s_utc, calc_e_utc, b_min, count_id=False, proc_id=False,
                             text_proc_id=False):
        payload = super()._build_chart_payload(wc, s_loc, calc_e_loc, s_utc, calc_e_utc, b_min, count_id, proc_id,
                                               text_proc_id)
        chart = payload.get('chart') if isinstance(payload, dict) else None
        if chart and wc.sudo().verify_line_ids and self.env.user.has_group(VERIFY_GROUP):
            payload['packing'] = self.env['mes.packing'].sudo()._chart_series(
                wc.sudo(), s_loc, s_utc, calc_e_utc, b_min, len(chart.get('production') or []))
        return payload

    def get_packing_trend(self, range_key='shift', mode='total', defect_key=''):
        workcenter = self._readable_for_popup()
        if not self.env.user.has_group(VERIFY_GROUP):
            return {'ok': False, 'error': _("VerifySystem is not enabled for you.")}
        return self.env['mes.packing'].sudo()._trend(workcenter, range_key, mode, defect_key)
