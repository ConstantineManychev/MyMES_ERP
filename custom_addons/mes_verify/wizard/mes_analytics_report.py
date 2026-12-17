from odoo import fields, models

from ..models.mes_packing import ideal_per_second, merge_windows
from ..models.mrp_workcenter import VERIFY_GROUP


class MesAnalyticsWizard(models.TransientModel):
    _inherit = 'mes.analytics.wizard'

    show_packed = fields.Boolean("Packed Qty", default=True, groups=VERIFY_GROUP)
    show_packing_waste = fields.Boolean("Packing Waste", default=True, groups=VERIFY_GROUP)
    show_packed_oee = fields.Boolean("Packed OEE (%)", default=True, groups=VERIFY_GROUP)

    def _build_time_blocks(self, machines, doc_bounds, context_data):
        blocks = super()._build_time_blocks(machines, doc_bounds, context_data)
        context_data['packing_blocks'] = blocks
        return blocks

    def _create_report_lines(self, report_data, context_data):
        super()._create_report_lines(report_data, context_data)
        blocks = context_data.get('packing_blocks')
        if not blocks or not self.env.user.has_group(VERIFY_GROUP):
            return
        spans = {}
        for p_name, m_id, start, end in zip(blocks['b_p_names'], blocks['b_m_ids'], blocks['b_t_ss'], blocks['b_t_es']):
            spans.setdefault((m_id, p_name), []).append((start, end))
        mac_to_wc = context_data['mac_to_wc']
        merged = {key: merge_windows(items) for key, items in spans.items() if mac_to_wc.get(key[0])}
        windows = [(key, mac_to_wc[key[0]], start, end) for key, items in merged.items() for start, end in items]
        packed = self.env['mes.packing']._packed(windows)
        if not packed:
            return
        workcenters = context_data['wc_dict']
        lines = self.env['mes.analytics.report.line'].search([('user_id', '=', self.env.user.id)])
        for line in lines:
            key = (line.machine_id.id, line.period_name)
            data = report_data.get(key)
            values = packed.get(key)
            if not data or not values:
                continue
            workcenter = workcenters[mac_to_wc[line.machine_id.id]]
            planned = sum((end - start).total_seconds() for start, end in merged.get(key, []))
            ideal = planned * ideal_per_second(workcenter)
            produced = data['prod_qty']
            waste = produced - values['cones'] if produced else 0.0
            line.write({
                'packed': values['cones'],
                'packed_outers': values['outers'],
                'packing_waste': waste,
                'packing_waste_pct': waste / produced * 100.0 if produced else 0.0,
                'packed_oee': values['cones'] / ideal * 100.0 if ideal > 0 else 0.0,
            })

    def _build_action_window(self):
        action = super()._build_action_window()
        if not self.env.user.has_group(VERIFY_GROUP):
            return action
        extra = [name for name, show in (('packed', self.show_packed), ('packing_waste', self.show_packing_waste),
                                         ('packing_waste_pct', self.show_packing_waste),
                                         ('packed_oee', self.show_packed_oee)) if show]
        if extra:
            measures = list(action['context'].get('pivot_measures') or []) + extra
            action['context'] = self._build_skd_context(measures)
        return action


class MesAnalyticsReportLine(models.TransientModel):
    _inherit = 'mes.analytics.report.line'

    packed = fields.Float("Packed Qty", group_operator="sum", digits=(16, 0))
    packed_outers = fields.Integer("Packed Outers", group_operator="sum")
    packing_waste = fields.Float("Packing Waste", group_operator="sum", digits=(16, 0))
    packing_waste_pct = fields.Float("Packing Waste (%)", group_operator="avg", digits=(16, 1))
    packed_oee = fields.Float("Packed OEE (%)", group_operator="avg", digits=(16, 1))
