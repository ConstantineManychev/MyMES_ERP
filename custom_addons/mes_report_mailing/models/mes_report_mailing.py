import base64
import io
import json
import logging
from datetime import datetime, time, timedelta

import pytz
import xlsxwriter
from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.safe_eval import safe_eval

from .mes_report_registry import REPORTS, WIZARD_DATE_FIELDS, report_selection

_logger = logging.getLogger(__name__)

PERIODS = [
    ('today', 'Today'),
    ('yesterday', 'Yesterday'),
    ('last_days', 'Last N Days, Including Today'),
    ('days_from', 'X Days From N Days Ago'),
    ('this_week', 'This Week'),
    ('last_week', 'Last Week'),
    ('this_month', 'This Month'),
    ('last_month', 'Last Month'),
]
DAYS_HELP = ("Last N Days: N days including today, up to the moment of sending (2 = yesterday and today). "
             "X Days From N Days Ago: X, the number of days.")
OFFSET_HELP = "X Days From N Days Ago: N, the first day; 0 is today, 1 is yesterday."
ITEM_PERIODS = [('mailing', "Mailing's Period")] + PERIODS
FREQUENCIES = [('daily', 'Every Day'), ('weekly', 'Every Week'), ('monthly', 'Every Month')]
WEEKDAYS = [(str(day), name) for day, name in enumerate(
    ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'])]
MAX_SHEET_NAME = 31
SHEET_FORBIDDEN = '[]:*?/\\'
ADMIN_GROUP = 'mes_core.group_mes_administrator'
WORKBOOK_OPTIONS = {'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False}


def check_days(records):
    for record in records:
        if record.period in ('last_days', 'days_from') and record.days < 1:
            raise ValidationError(_("The period needs at least 1 day."))
        if record.period == 'days_from' and record.offset_days < 0:
            raise ValidationError(_("Starting Days Ago cannot be negative."))


class DiscardChanges(Exception):
    pass


def sheet_name(title, used):
    clean = ''.join('-' if char in SHEET_FORBIDDEN else char for char in title)[:MAX_SHEET_NAME] or 'Report'
    name = clean
    number = 2
    while name.lower() in used:
        suffix = f' {number}'
        name = clean[:MAX_SHEET_NAME - len(suffix)] + suffix
        number += 1
    used.add(name.lower())
    return name


class MesReportMailingItem(models.Model):
    _name = 'mes.report.mailing.item'
    _description = 'Saved Report For Mailings'
    _order = 'name'

    name = fields.Char(string='Name', required=True)
    report_type = fields.Selection(selection=lambda self: report_selection(), string='Report', required=True)
    params = fields.Text(string='Filters', readonly=True, default='{}',
                         help="The report's own filters and options, saved from the report form.")
    params_summary = fields.Text(string='Filter Summary', compute='_compute_params_summary')
    workcenter_ids = fields.Many2many('mrp.workcenter', string='Machines', help="Leave empty for all machines.")
    period = fields.Selection(ITEM_PERIODS, string='Period', required=True, default='mailing',
                              help="Counted back from the moment the mailing is sent.")
    days = fields.Integer(string='Days', default=7, help=DAYS_HELP)
    offset_days = fields.Integer(string='Starting Days Ago', default=7, help=OFFSET_HELP)
    uses_wizard = fields.Boolean(compute='_compute_uses_wizard')
    mailing_ids = fields.Many2many('mes.report.mailing', 'mes_report_mailing_item_rel', 'item_id', 'mailing_id',
                                   string='Mailings')
    company_id = fields.Many2one('res.company', string='Company', required=True,
                                 default=lambda self: self.env.company)

    @api.constrains('days', 'offset_days', 'period')
    def _check_days(self):
        check_days(self)

    @api.depends('report_type')
    def _compute_uses_wizard(self):
        for item in self:
            item.uses_wizard = bool(REPORTS.get(item.report_type, {}).get('wizard'))

    @api.depends('params', 'report_type')
    def _compute_params_summary(self):
        for item in self:
            entry = REPORTS.get(item.report_type, {})
            values = item._params()
            if not entry.get('wizard') or not values:
                item.params_summary = False
                continue
            model = self.env[entry['wizard']]
            lines = []
            for name, value in sorted(values.items()):
                field = model._fields.get(name)
                if not field or value in (False, None, [], ''):
                    continue
                if field.groups and not self.user_has_groups(field.groups):
                    continue
                if field.type in ('many2one', 'many2many'):
                    ids = value if isinstance(value, list) else [value]
                    shown = ', '.join(self.env[field.comodel_name].browse(ids).exists().mapped('display_name'))
                elif field.type == 'selection':
                    shown = dict(field._description_selection(self.env)).get(value, value)
                elif field.type == 'boolean':
                    shown = _("Yes")
                else:
                    shown = value
                lines.append(f"{field.string}: {shown}")
            item.params_summary = '\n'.join(lines)

    def _params(self):
        self.ensure_one()
        try:
            values = json.loads(self.params or '{}')
        except ValueError:
            return {}
        return values if isinstance(values, dict) else {}

    def _wizard_values(self, model):
        values = {}
        for name, value in self._params().items():
            field = model._fields.get(name)
            if not field or name in WIZARD_DATE_FIELDS:
                continue
            if field.groups and not self.user_has_groups(field.groups):
                continue
            if field.type == 'many2many':
                values[name] = [(6, 0, self.env[field.comodel_name].browse(value or []).exists().ids)]
            elif field.type == 'many2one':
                values[name] = self.env[field.comodel_name].browse(value).exists().id if value else False
            else:
                values[name] = value
        return values

    def action_edit_filters(self):
        self.ensure_one()
        entry = REPORTS[self.report_type]
        if not entry.get('wizard'):
            raise UserError(_("This report is filtered by the machines on this form."))
        model = self.env[entry['wizard']]
        context = {f'default_{name}': value for name, value in self._wizard_values(model).items()}
        context['mailing_item_id'] = self.id
        return {
            'type': 'ir.actions.act_window',
            'name': _("Filters For %s", self.name),
            'res_model': entry['wizard'],
            'view_mode': 'form',
            'target': 'new',
            'context': context,
        }

    def _run(self, start, end):
        self.ensure_one()
        entry = REPORTS[self.report_type]
        if entry.get('wizard'):
            model = self.env[entry['wizard']]
            wizard = model.create(dict(self._wizard_values(model), start_datetime=start, end_datetime=end))
            action = wizard.action_generate_report()
            if not action or action.get('type') != 'ir.actions.act_window':
                return None
            result_model = self.env[action['res_model']]
            domain = action.get('domain') or []
        else:
            action = self.env['ir.actions.act_window']._for_xml_id(entry['action'])
            result_model = self.env[action['res_model']]
            company = self.company_id
            zone = pytz.timezone(company.tz or 'UTC')
            first = pytz.utc.localize(start).astimezone(zone).date()
            last = (pytz.utc.localize(end).astimezone(zone) - timedelta(seconds=1)).date()
            domain = [(entry['date_field'], '>=', first), (entry['date_field'], '<=', last)]
            if self.workcenter_ids:
                domain.append((entry['machine_field'], 'in', self.workcenter_ids.ids))
            if action.get('domain'):
                base = action['domain']
                domain += safe_eval(base, {'uid': self.env.uid}) if isinstance(base, str) else base
            if isinstance(action.get('context'), str):
                action['context'] = safe_eval(action['context'], {'uid': self.env.uid})
        return self.env['mes.report.render']._build_table(result_model, domain, action)


class MesReportMailing(models.Model):
    _name = 'mes.report.mailing'
    _description = 'Report Mailing'
    _order = 'name'

    name = fields.Char(string='Name', required=True)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one('res.company', string='Company', required=True,
                                 default=lambda self: self.env.company)
    user_id = fields.Many2one(
        'res.users', string='Run As', required=True, default=lambda self: self.env.user,
        domain="[('share', '=', False)]",
        help="The reports are built with this user's access rights. A user with VerifySystem gets the Verify "
             "columns too. Building a report replaces this user's open report of the same kind.")
    item_ids = fields.Many2many('mes.report.mailing.item', 'mes_report_mailing_item_rel', 'mailing_id', 'item_id',
                                string='Reports', required=True)
    period = fields.Selection(PERIODS, string='Period', required=True, default='yesterday')
    days = fields.Integer(string='Days', default=7, help=DAYS_HELP)
    offset_days = fields.Integer(string='Starting Days Ago', default=7, help=OFFSET_HELP)
    frequency = fields.Selection(FREQUENCIES, string='Send', required=True, default='daily')
    weekday = fields.Selection(WEEKDAYS, string='Day Of Week', default='0')
    month_day = fields.Integer(string='Day Of Month', default=1, help="1 to 28.")
    send_hour = fields.Integer(string='Send At (Hour)', default=7, help="Local hour, 0 to 23.")
    recipient_ids = fields.Many2many('res.users', 'mes_report_mailing_user_rel', 'mailing_id', 'user_id',
                                     string='Recipients', domain="[('share', '=', False)]")
    email_to = fields.Char(string='Other Addresses', help="Email addresses separated by commas.")
    last_sent_at = fields.Datetime(string='Last Sent', readonly=True, copy=False)
    last_attempt_at = fields.Datetime(string='Last Attempt', readonly=True, copy=False,
                                      help="When the mailing was last built, sent or not.")
    last_error = fields.Text(string='Last Error', readonly=True, copy=False)
    is_admin = fields.Boolean(compute='_compute_is_admin')

    def _compute_is_admin(self):
        admin = self.env.user.has_group(ADMIN_GROUP)
        for mailing in self:
            mailing.is_admin = admin

    @api.constrains('send_hour', 'month_day', 'days', 'offset_days', 'period')
    def _check_numbers(self):
        for mailing in self:
            if not 0 <= mailing.send_hour <= 23:
                raise ValidationError(_("The hour must be between 0 and 23."))
            if not 1 <= mailing.month_day <= 28:
                raise ValidationError(_("The day of the month must be between 1 and 28."))
        check_days(self)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._check_run_as(vals.get('user_id'))
        return super().create(vals_list)

    def write(self, vals):
        self._check_runner()
        if 'user_id' in vals:
            self._check_run_as(vals['user_id'])
        return super().write(vals)

    def unlink(self):
        self._check_runner()
        return super().unlink()

    def _may_act_for_others(self):
        return self.env.is_superuser() or self.env.user.has_group(ADMIN_GROUP)

    def _check_run_as(self, user_id):
        if user_id and user_id != self.env.uid and not self._may_act_for_others():
            raise AccessError(_("Only an MES administrator can run a mailing as another user."))

    def _check_runner(self):
        if self._may_act_for_others():
            return
        foreign = self.filtered(lambda mailing: mailing.user_id != self.env.user)
        if foreign:
            raise AccessError(_("%(mailing)s runs as %(user)s. Only an MES administrator can change, send or "
                                "preview it.", mailing=foreign[0].name, user=foreign[0].user_id.name))

    def _day_start(self, day):
        shift = self.env['mes.shift'].sudo().search([('company_id', '=', self.company_id.id)],
                                                    order='start_hour asc', limit=1)
        hours = shift.start_hour if shift else 0.0
        local = datetime.combine(day, time()) + timedelta(hours=hours)
        zone = pytz.timezone(self.company_id.tz or 'UTC')
        return zone.localize(local, is_dst=False).astimezone(pytz.utc).replace(tzinfo=None, second=0, microsecond=0)

    def _window(self, period=None, days=None, offset=None, now=None):
        self.ensure_one()
        period = period or self.period
        days = days if days is not None else self.days
        offset = offset if offset is not None else self.offset_days
        now = now or fields.Datetime.now()
        zone = pytz.timezone(self.company_id.tz or 'UTC')
        local_now = pytz.utc.localize(now).astimezone(zone).replace(tzinfo=None)
        today = local_now.date()
        if self._day_start(today) > now:
            today -= timedelta(days=1)
        monday = today - timedelta(days=today.weekday())
        first = today.replace(day=1)
        previous_first = (first - timedelta(days=1)).replace(day=1)
        bounds = {
            'today': (today, None),
            'yesterday': (today - timedelta(days=1), today),
            'last_days': (today - timedelta(days=max(days, 1) - 1), None),
            'days_from': (today - timedelta(days=max(offset, 0)),
                          today - timedelta(days=max(offset, 0)) + timedelta(days=max(days, 1))),
            'this_week': (monday, None),
            'last_week': (monday - timedelta(days=7), monday),
            'this_month': (first, None),
            'last_month': (previous_first, first),
        }
        start_day, end_day = bounds[period]
        end = min(self._day_start(end_day), now) if end_day else now
        return self._day_start(start_day), end

    def _item_window(self, item, now):
        if item.period == 'mailing':
            return self._window(now=now)
        return self._window(item.period, item.days, item.offset_days, now)

    def _isolated_run(self, item, start, end):
        result = {}
        try:
            with self.env.cr.savepoint():
                result['table'] = item._run(start, end)
                raise DiscardChanges()
        except DiscardChanges:
            pass
        finally:
            self.env.invalidate_all()
        return result.get('table')

    def _period_label(self, start, end):
        zone = pytz.timezone(self.company_id.tz or 'UTC')
        fmt = '%d/%m/%Y %H:%M'
        return '%s – %s' % (pytz.utc.localize(start).astimezone(zone).strftime(fmt),
                            pytz.utc.localize(end).astimezone(zone).strftime(fmt))

    def _is_due(self, local_now):
        self.ensure_one()
        if local_now.hour < self.send_hour:
            return False
        if self.frequency == 'weekly' and str(local_now.weekday()) != (self.weekday or '0'):
            return False
        if self.frequency == 'monthly' and local_now.day != self.month_day:
            return False
        last = self.last_attempt_at or self.last_sent_at
        if not last:
            return True
        last_local = pytz.utc.localize(last).astimezone(local_now.tzinfo)
        return last_local.date() < local_now.date()

    @api.model
    def _cron_send(self):
        for company in self.env['res.company'].search([]):
            zone = pytz.timezone(company.tz or 'UTC')
            local_now = pytz.utc.localize(fields.Datetime.now()).astimezone(zone)
            for mailing in self.search([('company_id', '=', company.id)]):
                if not mailing._is_due(local_now):
                    continue
                try:
                    mailing._send()
                    self.env.cr.commit()
                except Exception as error:
                    self.env.cr.rollback()
                    _logger.exception("Report mailing %s could not be sent", mailing.name)
                    mailing.write({'last_error': str(error)[:1000], 'last_attempt_at': fields.Datetime.now()})
                    self.env.cr.commit()

    def _build(self):
        self.ensure_one()
        now = fields.Datetime.now()
        start, end = self._window(now=now)
        runner = self.user_id
        sections = []
        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output, WORKBOOK_OPTIONS)
        used = set()
        for item in self.item_ids:
            item_start, item_end = self._item_window(item, now)
            period = self._period_label(item_start, item_end)
            heading = Markup('<h3 style="margin-bottom:2px;">%s</h3><p style="color:#6c757d;margin-top:0;">%s</p>') % (
                item.name, period)
            item_env = item.with_user(runner).with_company(self.company_id).with_context(
                lang=runner.lang, tz=self.company_id.tz or runner.tz)
            try:
                table = self._isolated_run(item_env, item_start, item_end)
            except Exception as error:
                _logger.warning("Report %s of mailing %s failed: %s", item.name, self.name, error)
                sections.append(heading + Markup('<p style="color:#c92a2a;">%s</p>') % _(
                    "The report could not be built: %s", error))
                continue
            if not table:
                sections.append(heading + Markup('<p>%s</p>') % _("No data."))
                continue
            render = self.env['mes.report.render'].with_user(runner).with_context(lang=runner.lang)
            sections.append(heading + render._html(table))
            render._xlsx_sheet(workbook, sheet_name(item.name, used), item.name, period, table)
        workbook.close()
        return start, end, Markup('').join(sections), output.getvalue()

    def _send(self):
        self.ensure_one()
        if not self.item_ids:
            raise UserError(_("Add at least one report to the mailing."))
        start, end, body, workbook = self._build()
        emails = [user.email for user in self.recipient_ids if user.email]
        emails += [email.strip() for email in (self.email_to or '').split(',') if email.strip()]
        if not emails:
            raise UserError(_("The mailing has no recipient with an email address."))
        stamp = pytz.utc.localize(start).astimezone(pytz.timezone(self.company_id.tz or 'UTC')).strftime('%Y-%m-%d')
        attachment = self.env['ir.attachment'].sudo().create({
            'name': f"{self.name} {stamp}.xlsx",
            'datas': base64.b64encode(workbook),
            'res_model': self._name,
            'res_id': self.id,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        })
        mail = self.env['mail.mail'].sudo().create({
            'subject': f"{self.name}, {self._period_label(start, end)}",
            'body_html': body,
            'email_to': ','.join(dict.fromkeys(emails)),
            'email_from': self.company_id.email or self.env.ref('base.user_root').email or False,
            'attachment_ids': [(4, attachment.id)],
            'auto_delete': True,
        })
        mail.send()
        failed = mail.exists().filtered(lambda record: record.state == 'exception')
        if failed:
            raise UserError(_("The email server did not accept the mailing: %s",
                              failed.failure_reason or _("no reason given")))
        moment = fields.Datetime.now()
        self.write({'last_sent_at': moment, 'last_attempt_at': moment, 'last_error': False})

    def action_send_now(self):
        self._check_runner()
        for mailing in self:
            mailing.sudo()._send()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'type': 'success', 'title': _("Report Mailing"), 'message': _("The mailing was sent.")},
        }

    def action_preview(self):
        self.ensure_one()
        self._check_runner()
        start, end, body, workbook = self.sudo()._build()
        preview = self.env['mes.report.mailing.preview'].create({
            'body': body,
            'excel': base64.b64encode(workbook),
            'excel_name': f"{self.name}.xlsx",
        })
        return {
            'type': 'ir.actions.act_window',
            'name': _("Preview"),
            'res_model': 'mes.report.mailing.preview',
            'view_mode': 'form',
            'res_id': preview.id,
            'target': 'new',
        }


class MesReportMailingPreview(models.TransientModel):
    _name = 'mes.report.mailing.preview'
    _description = 'Report Mailing Preview'

    body = fields.Html(string='Email', readonly=True, sanitize=False)
    excel = fields.Binary(string='Excel File', readonly=True)
    excel_name = fields.Char(string='File Name')
