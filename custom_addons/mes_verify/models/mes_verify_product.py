from odoo import fields, models


class MesVerifyProduct(models.Model):
    _name = 'mes.verify.product'
    _description = 'VerifySystem Product Mapped To An Odoo Product'
    _order = 'product_id desc, name'

    name = fields.Char(string='Verify Product', required=True, index=True,
                       help="The product name exactly as Verify shows it on the job's outer step.")
    verify_product_code = fields.Char(string='Verify Product ID', readonly=True)
    product_id = fields.Many2one('product.product', string='Odoo Product', ondelete='restrict',
                                 help="The variant with its characteristics that the machine makes for this "
                                      "Verify product.")
    company_id = fields.Many2one('res.company', string='Company', required=True,
                                 default=lambda self: self.env.company)
    cones_per_outer = fields.Integer(
        string='Cones Per Outer (Override)',
        help="Leave 0 to use Verify: units per outer, times cones per pack for consumer packs.")
    cones_per_pack = fields.Integer(
        string='Cones Per Pack',
        help="For consumer packs: cones in one pack. Leave 0 to take it from the product characteristic chosen "
             "in Settings.")
    last_seen_at = fields.Datetime(string='Last Seen In Verify', readonly=True)
    last_line_name = fields.Char(string='Last Seen On Line', readonly=True)
    note = fields.Char(string='Note')

    _sql_constraints = [
        ('company_name_uniq', 'unique(company_id, name)', 'This Verify product is already mapped.'),
    ]

    def write(self, vals):
        result = super().write(vals)
        if {'cones_per_outer', 'cones_per_pack', 'product_id'} & set(vals):
            self.env['mes.production.report'].sudo().search([('verify_mapping_id', 'in', self.ids)])._recompute_cones()
        return result
