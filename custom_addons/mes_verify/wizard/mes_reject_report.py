import pytz

from odoo import _, api, fields, models

from ..models.mes_packing import ideal_per_second, merge_windows
from ..models.mrp_workcenter import VERIFY_GROUP

NO_KEY = (None, None, None, None)


class MesRejectReportWizard(models.TransientModel):
    _inherit = 'mes.reject.report.wizard'

    show_packing = fields.Boolean("Packed, Packing Waste And Packed OEE", default=True, groups=VERIFY_GROUP)

    def action_generate_report(self):
        action = super().action_generate_report()
        if not action or not self.env.user.has_group(VERIFY_GROUP) or not self.show_packing:
            return action
        self._add_packing_rows()
        measures = list(action['context'].get('pivot_measures') or [])
        action['context'] = self._build_skd_context(measures + ['packed_qty', 'packing_waste_qty', 'packed_oee'])
        return action

    def _add_packing_rows(self):
        now = fields.Datetime.now()
        places = {}
        windows = []
        count_windows = []
        tags = set()
        for machine in self._get_filtered_machines():
            workcenter = self.env['mrp.workcenter'].search([('machine_settings_id', '=', machine.id)], limit=1)
            if not workcenter or not workcenter.verify_line_ids or not workcenter.production_count_id:
                continue
            count_tag, is_cumulative = workcenter.production_count_id.get_count_config_for_machine(machine)
            if not count_tag:
                continue
            tags.add(count_tag)
            zone = pytz.timezone(workcenter.company_id.tz or 'UTC')
            periods = self._get_logical_periods(self.start_datetime, self.end_datetime,
                                                self.env['mes.shift'].search(
                                                    [('company_id', '=', workcenter.company_id.id)],
                                                    order='start_hour asc'),
                                                workcenter.company_id.tz or 'UTC')
            for p_name, blocks in periods.items():
                blocks = [(start, min(end, now)) for start, end in blocks if start < now]
                if not blocks:
                    continue
                working = merge_windows(self._working_intervals(machine, workcenter, blocks))
                if not working:
                    continue
                key = (machine.id, p_name)
                places[key] = {'machine': machine, 'workcenter': workcenter, 'tag': count_tag,
                               'cumulative': is_cumulative, 'produced': 0.0,
                               'planned': sum((end - start).total_seconds() for start, end in working)}
                for start, end in working:
                    windows.append((key, workcenter.id, start, end))
                    count_windows.append((key, machine.name) + self._local_window(zone, start, end))
        if not places:
            return
        for key, machine_name, tag, sum_value, cum_value in self._fetch_window_counts(count_windows, list(tags)):
            place = places.get(key)
            if place and tag == place['tag']:
                place['produced'] += float(cum_value if place['cumulative'] else sum_value)
        packed = self.env['mes.packing']._packed(windows)
        names = self._slice_names(set())
        rows = []
        for (m_id, p_name), place in places.items():
            values = packed.get((m_id, p_name))
            if not values:
                continue
            machine = place['machine']
            workcenter = place['workcenter']
            produced = place['produced']
            row = dict(
                self._slice_values(machine, workcenter, p_name, NO_KEY, names),
                **self._shared_labels(machine.name, p_name, NO_KEY, names),
                row_kind='fact',
                qty=0.0,
                qty_per_hour=0.0,
                packed_qty=values['cones'],
                packing_waste_qty=produced - values['cones'] if produced else 0.0,
                packing_produced_qty=produced,
                packing_ideal_qty=place['planned'] * ideal_per_second(workcenter),
                row_group_label=self._packing_label(machine.name, p_name, names, 'row'),
                col_group_label=self._packing_label(machine.name, p_name, names, 'col'),
            )
            row['packed_oee'] = row['packed_qty'] / row['packing_ideal_qty'] * 100.0 \
                if row['packing_ideal_qty'] > 0 else 0.0
            row['packing_waste_pct'] = row['packing_waste_qty'] / produced * 100.0 if produced else 0.0
            rows.append(row)
        self.env['mes.reject.report.line']._insert_rows(rows)

    def _packing_label(self, machine_name, p_name, names, axis):
        prefix = 'row' if axis == 'row' else 'col'
        parts = self._slice_label_parts(machine_name, NO_KEY, names, axis)
        if getattr(self, f'{prefix}_by_cnt') != 'none':
            parts.append(_("Packing"))
        if getattr(self, f'{prefix}_by_period'):
            parts.append(p_name)
        return " | ".join(parts) if parts else "All Data"


class MesRejectReportLine(models.TransientModel):
    _inherit = 'mes.reject.report.line'
    _sum_fields = ('qty', 'packed_qty', 'packing_waste_qty', 'packing_produced_qty', 'packing_ideal_qty')
    _rate_fields = ('qty_per_hour', 'packed_oee', 'packing_waste_pct')

    packed_qty = fields.Float(string="Packed Qty", group_operator="sum", digits=(16, 0))
    packing_waste_qty = fields.Float(string="Packing Waste", group_operator="sum", digits=(16, 0))
    packing_produced_qty = fields.Float(string="Produced For Packing", group_operator="sum", digits=(16, 0))
    packing_ideal_qty = fields.Float(string="Ideal For Packing", group_operator="sum", digits=(16, 0))
    packed_oee = fields.Float(string="Packed OEE (%)", group_operator="sum", digits=(16, 1))
    packing_waste_pct = fields.Float(string="Packing Waste (%)", group_operator="sum", digits=(16, 1))

    @api.model
    def _cell_measures(self, sums, run_hours):
        measures = super()._cell_measures(sums, run_hours)
        ideal = sums.get('packing_ideal_qty') or 0.0
        produced = sums.get('packing_produced_qty') or 0.0
        measures['packed_oee'] = (sums.get('packed_qty') or 0.0) / ideal * 100.0 if ideal > 0 else 0.0
        measures['packing_waste_pct'] = (sums.get('packing_waste_qty') or 0.0) / produced * 100.0 if produced else 0.0
        return measures
