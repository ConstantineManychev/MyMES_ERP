from odoo import models, fields


class MrpWorkcenter(models.Model):
    _inherit = 'mrp.workcenter'

    insight_priority = fields.Selection([
        ('high', 'High'),
        ('normal', 'Normal'),
        ('idle', 'Normally Not Run'),
    ], string='Report Priority', default='normal', required=True,
        help="High machines come first in the daily report. Machines that are normally not run are "
             "mentioned only when they ran.")
