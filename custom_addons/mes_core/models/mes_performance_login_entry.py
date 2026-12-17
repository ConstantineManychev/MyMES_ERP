from odoo import fields, models, api, _

from .mes_timeline import FAR_FUTURE, changed_login_regions

ATTRIBUTION_FIELDS = {'workcenter_id', 'employee_id', 'login_at', 'logout_at'}


class MesPerformanceLoginEntry(models.Model):
    _name = 'mes.performance.login.entry'
    _description = 'Kiosk Login History'
    _order = 'login_at desc'

    workcenter_id = fields.Many2one('mrp.workcenter', required=True, ondelete='cascade', index=True)
    employee_id = fields.Many2one('hr.employee', required=True, ondelete='restrict')
    job_title = fields.Char(related='employee_id.job_title', store=True, readonly=True)
    role = fields.Selection([
        ('operator', 'Operator'),
        ('supervisor', 'Supervisor'),
        ('technician', 'Technician'),
    ], required=True, index=True)
    login_at = fields.Datetime(required=True, default=fields.Datetime.now, index=True)
    logout_at = fields.Datetime(index=True)
    login_method = fields.Selection([
        ('manual', 'Login/PIN'),
        ('fob', 'FOB Scan'),
    ], default='manual')
    duration_minutes = fields.Float(compute='_compute_duration_minutes', store=True, group_operator='sum')
    session_id = fields.Many2one('mes.kiosk.session', ondelete='set null', index=True)
    login_count_ids = fields.One2many('mes.performance.login.count', 'login_entry_id', string='Counts')

    @api.depends('login_at', 'logout_at')
    def _compute_duration_minutes(self):
        now = fields.Datetime.now()
        for rec in self:
            if not rec.login_at:
                rec.duration_minutes = 0.0
                continue
            end = rec.logout_at or now
            rec.duration_minutes = (end - rec.login_at).total_seconds() / 60.0

    def _attribution_key(self):
        self.ensure_one()
        return (self.workcenter_id.id, self.employee_id.id, self.login_at, self.logout_at or FAR_FUTURE)

    def _attribution_regions(self):
        return [(rec.workcenter_id.id, rec.login_at, rec.logout_at or FAR_FUTURE) for rec in self]

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        self._queue_login_count_regions(records._attribution_regions())
        return records

    def write(self, vals):
        if not ATTRIBUTION_FIELDS & set(vals):
            return super().write(vals)
        before = {rec.id: rec._attribution_key() for rec in self}
        result = super().write(vals)
        regions = []
        for rec in self:
            regions += changed_login_regions(before[rec.id], rec._attribution_key())
        self._queue_login_count_regions(regions)
        return result

    def unlink(self):
        regions = self._attribution_regions()
        result = super().unlink()
        self._queue_login_count_regions(regions)
        return result

    @api.model
    def _queue_login_count_regions(self, regions):
        Report = self.env['mes.machine.performance'].sudo()
        Workcenter = self.env['mrp.workcenter'].sudo()
        for workcenter_id, start, end in regions:
            if workcenter_id and start and start < end:
                Report._queue_login_counts(Workcenter.browse(workcenter_id), start, end)

    def action_open_login_counts(self):
        self.ensure_one()
        action = self.env['ir.actions.actions']._for_xml_id('mes_core.action_mes_login_count')
        action['domain'] = [('login_entry_id', '=', self.id)]
        action['context'] = {'search_default_group_product': 1}
        action['name'] = _("Counts: %(employee)s, %(machine)s",
                           employee=self.employee_id.name, machine=self.workcenter_id.name)
        return action
