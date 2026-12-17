from odoo import http
from odoo.http import request

from odoo.addons.mes_core.controllers.kiosk import MesKioskController

from ..models.mrp_workcenter import VERIFY_GROUP


class MesVerifyKioskController(MesKioskController):

    @http.route('/mes/verify/packing_trend', type='json', auth='user')
    def verify_packing_trend(self, workcenter_id, range_key='shift', mode='total', defect_key=''):
        workcenter = self._validate_workcenter_access(workcenter_id)
        if not request.env.user.has_group(VERIFY_GROUP):
            return {'ok': False, 'error': 'VerifySystem is not enabled for this user.'}
        return request.env['mes.packing'].sudo()._trend(workcenter.sudo(), range_key, mode, defect_key)

    @http.route('/mes/verify/packing_breakdown', type='json', auth='user')
    def verify_packing_breakdown(self, workcenter_id):
        workcenter = self._validate_workcenter_access(workcenter_id)
        if not self._verify_visible(workcenter):
            return {'ok': False, 'error': 'VerifySystem is not enabled for this user.'}
        return workcenter.sudo()._packing_breakdown()

    @http.route('/mes/kiosk/previous_shift_summary', type='json', auth='user')
    def kiosk_previous_shift_summary(self, workcenter_id):
        result = super().kiosk_previous_shift_summary(workcenter_id)
        workcenter = self._validate_workcenter_access(workcenter_id)
        if not result.get('ok') or not self._verify_visible(workcenter):
            return result
        start_local, end_local = request.env['mes.shift'].sudo().get_previous_worked_shift_window(workcenter)
        if not start_local:
            return result
        result['packing'] = workcenter.sudo()._previous_shift_packing(
            start_local, end_local, result.get('produced') or 0.0, result.get('runtime_hours') or 0.0,
            result.get('planned_hours_elapsed') or 0.0)
        return result

    @http.route('/mes/kiosk/shift_comparison', type='json', auth='user')
    def kiosk_shift_comparison(self, workcenter_id, kind):
        if kind != 'packing':
            return super().kiosk_shift_comparison(workcenter_id, kind)
        workcenter = self._validate_workcenter_access(workcenter_id)
        if not self._verify_visible(workcenter):
            return {'ok': False, 'error': 'VerifySystem is not enabled for this user.'}
        return workcenter.sudo()._packing_defect_comparison()

    def _verify_visible(self, workcenter):
        return bool(workcenter.sudo().verify_line_ids) and request.env.user.has_group(VERIFY_GROUP)

    def _serialize_workcenter_state(self, wc, include_pending=False):
        payload = super()._serialize_workcenter_state(wc, include_pending=include_pending)
        visible = self._verify_visible(wc)
        payload['workcenter']['verify_linked'] = visible
        if visible:
            source = wc.sudo()
            payload['workcenter'].update({
                'current_packed': source.current_packed,
                'current_packing_waste_pct': source.current_packing_waste_pct,
                'current_packed_oee': source.current_packed_oee,
                'current_packed_per_hour': source.current_packed_per_hour,
                'current_packed_per_planned_hour': source.current_packed_per_planned_hour,
                'current_top_packing_defect': source.current_top_packing_defect or '',
            })
        return payload
