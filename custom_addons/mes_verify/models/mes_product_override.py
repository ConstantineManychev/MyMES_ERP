from odoo import api, fields, models


class MesProductOverride(models.Model):
    _inherit = 'mes.product.override'

    origin = fields.Selection(selection_add=[('verify', 'VerifySystem')], ondelete={'verify': 'set default'})
    verify_job_id = fields.Integer(string='Verify Job', readonly=True)

    @api.depends('product_id', 'workcenter_id')
    def _compute_display_name(self):
        for entry in self:
            entry.display_name = ' · '.join(part for part in (entry.workcenter_id.name, entry.product_id.display_name)
                                            if part)
