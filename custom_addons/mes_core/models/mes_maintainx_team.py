from odoo import fields, models


class MesMaintainxTeam(models.Model):
    _name = 'mes.maintainx.team'
    _description = 'MaintainX Team'
    _order = 'name'

    name = fields.Char(string='Team', required=True)
    maintainx_id = fields.Integer(string='MaintainX ID', required=True, index=True)
    company_id = fields.Many2one('res.company', string='Company', required=True, ondelete='cascade',
                                 default=lambda self: self.env.company)
    active = fields.Boolean(string='Active', default=True)

    _sql_constraints = [
        ('company_team_uniq', 'unique(company_id, maintainx_id)', 'This MaintainX team is already loaded.'),
    ]
