import logging
from datetime import timedelta

from odoo import models, fields, api, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

IMMEDIATE_LIMIT = 30


class MesLoginCountWizard(models.TransientModel):
    _name = 'mes.login.count.wizard'
    _description = 'Recalculate Counts By Login'

    workcenter_ids = fields.Many2many('mrp.workcenter', string='Machines',
                                      domain=[('machine_settings_id', '!=', False)],
                                      help="Leave empty to recalculate every machine.")
    date_from = fields.Date(string='From Shift Date', required=True,
                            default=lambda self: fields.Date.context_today(self) - timedelta(days=7))
    date_to = fields.Date(string='To Shift Date', required=True, default=fields.Date.context_today)
    mode = fields.Selection([
        ('skip', 'Skip shifts that already have counts'),
        ('overwrite', 'Recalculate every shift'),
    ], string='Shifts With Counts', required=True, default='skip')
    shift_count = fields.Integer(string='Closed Shifts', compute='_compute_summary')
    filled_count = fields.Integer(string='Already Have Counts', compute='_compute_summary')

    def _target_domain(self):
        self.ensure_one()
        domain = [
            ('state', '=', 'done'),
            ('date', '>=', self.date_from),
            ('date', '<=', self.date_to),
            ('machine_id.machine_settings_id', '!=', False),
        ]
        if self.workcenter_ids:
            domain.append(('machine_id', 'in', self.workcenter_ids.ids))
        return domain

    @api.depends('workcenter_ids', 'date_from', 'date_to')
    def _compute_summary(self):
        Report = self.env['mes.machine.performance'].sudo()
        for wizard in self:
            if not wizard.date_from or not wizard.date_to or wizard.date_to < wizard.date_from:
                wizard.shift_count = wizard.filled_count = 0
                continue
            domain = wizard._target_domain()
            wizard.shift_count = Report.search_count(domain)
            wizard.filled_count = Report.search_count(domain + [('login_count_ids', '!=', False)])

    def action_recalculate(self):
        self.ensure_one()
        if self.date_to < self.date_from:
            raise UserError(_("The end date must not be before the start date."))
        Report = self.env['mes.machine.performance'].sudo()
        domain = self._target_domain()
        total = Report.search_count(domain)
        if self.mode == 'skip':
            domain.append(('login_count_ids', '=', False))
        reports = Report.search(domain, order='date desc, id desc')
        now_reports, later_reports = reports[:IMMEDIATE_LIMIT], reports[IMMEDIATE_LIMIT:]
        if later_reports:
            later_reports.write({'login_counts_state': 'queued'})
        failed = now_reports._fill_login_counts_safely()
        message = _(
            "%(done)s shifts recalculated, %(queued)s queued for the background job, "
            "%(skipped)s skipped, %(failed)s failed.",
            done=len(now_reports) - len(failed),
            queued=len(later_reports),
            skipped=total - len(reports),
            failed=len(failed),
        )
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _("Counts By Login"),
                'message': message,
                'type': 'warning' if failed else 'success',
                'sticky': bool(later_reports or failed),
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }
