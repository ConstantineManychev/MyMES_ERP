from odoo import http

from odoo.addons.mes_core.controllers.kiosk import MesKioskController


class MesKioskStandardController(MesKioskController):

    @http.route('/mes/kiosk/standard', type='json', auth='user')
    def kiosk_standard(self, workcenter_id):
        wc = self._validate_workcenter_access(workcenter_id)
        return dict(wc._standard_snapshot(), ok=True)

    def _serialize_workcenter_state(self, wc, include_pending=False):
        payload = super()._serialize_workcenter_state(wc, include_pending=include_pending)
        payload['standard_available'] = wc.sudo()._has_machine_standard()
        return payload
