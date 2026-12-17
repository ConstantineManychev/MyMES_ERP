import logging

import pytz
from markupsafe import Markup

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError

from .mes_shift_digest import SECTIONS

_logger = logging.getLogger(__name__)

PERIODS = [('24', 'Daily, Last 24 Hours'), ('168', 'Weekly, Last 7 Days')]
WEEKDAYS = [(str(day), name) for day, name in enumerate(
    ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'])]


class MesInsightSubscription(models.Model):
    _name = 'mes.insight.subscription'
    _description = 'Who Gets Which Report'
    _order = 'name'

    name = fields.Char(string='Name', required=True)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one('res.company', string='Company', required=True, default=lambda self: self.env.company)
    period = fields.Selection(PERIODS, string='Report', required=True, default='24')
    weekday = fields.Selection(WEEKDAYS, string='Day', default='0', help="Day of the week for the weekly report.")
    send_hour = fields.Integer(string='Send At (Hour)', default=7, help="Local hour, 0 to 23.")
    show_machines = fields.Boolean(string='Machines And Recurring Problems', default=True)
    show_operators = fields.Boolean(
        string='Operators', default=False,
        help="Findings about operators. Send them only to people who may see them.")
    show_tasks = fields.Boolean(string='Open Tasks', default=False)
    machine_ids = fields.Many2many('mrp.workcenter', string='Only These Machines',
                                   help="Leave empty for all machines.")
    lang_ids = fields.Many2many('res.lang', string='Languages', required=True,
                                domain="[('active', '=', True)]",
                                default=lambda self: self.env['res.lang'].search([('code', '=', 'en_US')], limit=1))
    partner_ids = fields.Many2many('res.partner', string='Recipients')
    email_to = fields.Char(string='Other Addresses', help="Email addresses separated by commas.")
    channel_ids = fields.Many2many('discuss.channel', string='Post In Channels')
    last_sent_at = fields.Datetime(string='Last Sent', readonly=True)
    last_digest_id = fields.Many2one('mes.shift.digest', string='Last Report', readonly=True, ondelete='set null')

    @api.constrains('send_hour')
    def _check_hour(self):
        for subscription in self:
            if not 0 <= subscription.send_hour <= 23:
                raise ValidationError(_("The hour must be between 0 and 23."))

    def _sections(self):
        self.ensure_one()
        chosen = {'machine': self.show_machines, 'operator': self.show_operators, 'tasks': self.show_tasks}
        return [key for key, _label in SECTIONS if chosen[key]]

    def _codes(self):
        self.ensure_one()
        return self.lang_ids.mapped('code') or ['en_US']

    @api.model
    def _all_language_codes(self, company, hours):
        subscriptions = self.search([('company_id', '=', company.id), ('period', '=', str(hours))])
        codes = []
        for code in subscriptions.mapped('lang_ids.code') or ['en_US']:
            if code not in codes:
                codes.append(code)
        return codes

    def _is_due(self, local_now):
        self.ensure_one()
        if local_now.hour < self.send_hour:
            return False
        if self.period == '168' and str(local_now.weekday()) != (self.weekday or '0'):
            return False
        if not self.last_sent_at:
            return True
        tz = local_now.tzinfo
        last_local = pytz.utc.localize(self.last_sent_at).astimezone(tz)
        return last_local.date() < local_now.date()

    @api.model
    def _send_due(self, company):
        tz = pytz.timezone(company.tz or 'UTC')
        local_now = pytz.utc.localize(fields.Datetime.now()).astimezone(tz)
        due = self.search([('company_id', '=', company.id)]).filtered(lambda item: item._is_due(local_now))
        if not due:
            return
        engine = self.env['mes.insight.engine']
        engine._refresh_operators(company, max_age_hours=1)
        for period in set(due.mapped('period')):
            hours = int(period)
            digest = self.env['mes.shift.digest'].search([
                ('company_id', '=', company.id), ('period_hours', '=', hours),
                ('report_date', '=', local_now.date())], order='id desc', limit=1)
            needed = self._all_language_codes(company, hours)
            if not digest or not set(needed) <= set(digest._language_codes()):
                digest = engine._build_digest(company, hours, needed)
                self.env.cr.commit()
            for subscription in due.filtered(lambda item: item.period == period):
                try:
                    subscription._deliver(digest)
                    self.env.cr.commit()
                except Exception:
                    _logger.exception("Report subscription %s could not be sent", subscription.name)
                    self.env.cr.rollback()

    def _compose(self, digest):
        self.ensure_one()
        blocks = []
        for code in self._codes():
            title = self.with_context(lang=code)._title(digest)
            body = digest._render(code, self._sections(), self.machine_ids or None)
            blocks.append(Markup('<h3>%s</h3>%s') % (title, body))
        return Markup('<hr/>').join(blocks)

    def _title(self, digest):
        label = _("Weekly production report") if digest.period_hours > 24 else _("Daily production report")
        return '%s, %s' % (label, fields.Date.to_string(digest.report_date))

    def _deliver(self, digest):
        self.ensure_one()
        body = self._compose(digest)
        title = self.with_context(lang=self._codes()[0])._title(digest)
        emails = [partner.email for partner in self.partner_ids if partner.email]
        emails += [email.strip() for email in (self.email_to or '').split(',') if email.strip()]
        if emails:
            self.env['mail.mail'].sudo().create({
                'subject': title,
                'body_html': body,
                'email_to': ','.join(emails),
                'email_from': self.company_id.email or self.env.ref('base.user_root').email or False,
                'auto_delete': True,
            }).send()
        author = self.env['mes.insight.assistant'].sudo()._partner()
        for channel in self.channel_ids:
            channel.sudo().message_post(body=body, author_id=author.id if author else False,
                                        message_type='comment', subtype_xmlid='mail.mt_comment')
        self.write({'last_sent_at': fields.Datetime.now(), 'last_digest_id': digest.id})
        digest.sudo().sent_at = fields.Datetime.now()

    def action_send_now(self):
        engine = self.env['mes.insight.engine'].sudo()
        for subscription in self:
            digest = engine._build_digest(subscription.company_id, int(subscription.period), subscription._codes())
            subscription.sudo()._deliver(digest)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'type': 'success', 'title': _("Reports"), 'message': _("The report was sent.")},
        }

    def action_preview(self):
        self.ensure_one()
        engine = self.env['mes.insight.engine'].sudo()
        digest = engine._build_digest(self.company_id, int(self.period), self._codes())
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'mes.shift.digest',
            'res_id': digest.id,
            'view_mode': 'form',
            'target': 'current',
        }
