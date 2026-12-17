from odoo import models, fields, api


class MesStandardPreview(models.TransientModel):
    _name = 'mes.standard.preview'
    _description = 'Standard Of A Machine For A Product'

    workcenter_id = fields.Many2one('mrp.workcenter', string='Machine', required=True)
    product_id = fields.Many2one('product.product', string='Product',
                                 domain="[('id', 'in', allowed_product_ids)]",
                                 help="Leave empty to see only the settings shared by every product.")
    allowed_product_ids = fields.Many2many('product.product', compute='_compute_allowed_product_ids')
    standard_html = fields.Html(string='Standard', compute='_compute_standard_html', sanitize=False)

    @api.depends('workcenter_id')
    def _compute_allowed_product_ids(self):
        for preview in self:
            templates = preview.workcenter_id._kiosk_product_templates() if preview.workcenter_id \
                else self.env['product.template']
            preview.allowed_product_ids = templates.product_variant_ids

    @api.depends('workcenter_id', 'product_id')
    def _compute_standard_html(self):
        for preview in self:
            preview.standard_html = preview.workcenter_id._standard_html(preview.product_id) \
                if preview.workcenter_id else False
