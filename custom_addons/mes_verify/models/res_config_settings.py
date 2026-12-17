import time

from odoo import Command, _, api, fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    verify_enabled = fields.Boolean(related='company_id.verify_enabled', readonly=False)
    verify_method = fields.Selection(related='company_id.verify_method', readonly=False)
    verify_login = fields.Char(related='company_id.verify_login', readonly=False)
    verify_password = fields.Char(related='company_id.verify_password', readonly=False)
    verify_tz = fields.Selection(related='company_id.verify_tz', readonly=False)
    verify_timeout = fields.Integer(related='company_id.verify_timeout', readonly=False)
    verify_run_budget = fields.Integer(related='company_id.verify_run_budget', readonly=False)
    verify_apply_products = fields.Boolean(related='company_id.verify_apply_products', readonly=False)
    verify_cones_attribute_id = fields.Many2one(related='company_id.verify_cones_attribute_id', readonly=False)
    verify_last_sync = fields.Datetime(related='company_id.verify_last_sync')
    verify_last_seconds = fields.Float(related='company_id.verify_last_seconds')
    verify_last_error = fields.Text(related='company_id.verify_last_error')
    verify_user_ids = fields.Many2many(
        'res.users', string='Users With Access', domain=[('share', '=', False)],
        help="Users who see VerifySystem data and menus while the sync is on.")

    @api.model
    def get_values(self):
        values = super().get_values()
        values['verify_user_ids'] = [Command.set(self.env['res.users']._verify_access_users().ids)]
        return values

    def _verify_notify(self, message, kind='success', reload=False):
        params = {'type': kind, 'title': _("VerifySystem"), 'message': message}
        if reload:
            params['next'] = {'type': 'ir.actions.client', 'tag': 'reload'}
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': params}

    def set_values(self):
        previous = {company: company.verify_cones_attribute_id for company in self.company_id}
        super().set_values()
        current = self.env['res.users']._verify_access_users()
        chosen = self.verify_user_ids.sudo()
        (current - chosen).write({'mes_verify_access': False})
        (chosen - current).write({'mes_verify_access': True})
        if previous.get(self.company_id) != self.company_id.verify_cones_attribute_id:
            self.env['mes.production.report'].sudo().search(
                [('company_id', '=', self.company_id.id), ('verify_line_id', '!=', False)])._recompute_cones()

    def action_verify_test(self):
        self.ensure_one()
        self.execute()
        company = self.company_id
        started = time.monotonic()
        jobs = self.env['mes.verify.sync']._run_interactive(company, lambda source: source.active_jobs())
        lines = {job.line_id or job.line_name for job in jobs}
        return self._verify_notify(_("Connected in %(seconds).1f s: %(jobs)s jobs in progress on %(lines)s lines.",
                                     seconds=time.monotonic() - started, jobs=len(jobs), lines=len(lines)))

    def action_verify_load_lines(self):
        self.ensure_one()
        self.execute()
        company = self.company_id
        Sync = self.env['mes.verify.sync']
        count = Sync._run_interactive(company, lambda source: Sync._load_lines(company, source))
        action = self.env['ir.actions.act_window']._for_xml_id('mes_verify.action_mes_verify_line')
        return action if count else self._verify_notify(_("Verify returned no lines."), 'warning')

    def action_verify_sync_now(self):
        self.ensure_one()
        self.execute()
        cron = self.env.ref('mes_verify.ir_cron_mes_verify_sync', raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()
        return self._verify_notify(_("The sync runs in the background within a minute."))
