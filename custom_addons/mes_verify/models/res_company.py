import time
from datetime import datetime

import pytz

from odoo import fields, models
from odoo.addons.base.models.res_partner import _tz_get

from ..tools.verify_source import CallClock, make_source, source_selection

DEFAULT_TIMEOUT = 60
DEFAULT_RUN_BUDGET = 100
CREDENTIAL_FIELDS = ('verify_method', 'verify_login', 'verify_password')


class ResCompany(models.Model):
    _inherit = 'res.company'

    verify_enabled = fields.Boolean(
        string='VerifySystem Sync',
        help="Turns the sync on for the company. While it is off, VerifySystem data and menus are hidden from "
             "everyone, including users who have VerifySystem access.")
    verify_method = fields.Selection(
        selection=lambda self: source_selection(), string='Sync Method', default='portal',
        help="How Odoo reads VerifySystem. Verify Portal reads the same pages the browser opens; it is not an "
             "official API and can stop working when Verify changes its site.")
    verify_login = fields.Char(string='Verify Login', groups='base.group_system',
                               help="The Verify account the sync logs in with. A person can keep using the same "
                                    "account in the browser.")
    verify_password = fields.Char(string='Verify Password', groups='base.group_system')
    verify_tz = fields.Selection(
        _tz_get, string='Verify Clock Time Zone', default=lambda self: self.env.company.tz or 'Europe/Dublin',
        help="Verify sends times without a time zone. They are read as local times of this zone.")
    verify_timeout = fields.Integer(string='Verify Request Timeout (s)', default=DEFAULT_TIMEOUT)
    verify_run_budget = fields.Integer(
        string='Seconds Per Sync Run', default=DEFAULT_RUN_BUDGET,
        help="A sync run starts no new request to Verify after this many seconds. Keep it below the Odoo time "
             "limit for scheduled jobs.")
    verify_apply_products = fields.Boolean(
        string='Change Machine Product From Verify',
        help="When Verify starts a job with another product, make a product correction on the machine. Off: the "
             "change waits on the Verify line and is not applied.")
    verify_cones_attribute_id = fields.Many2one(
        'product.attribute', string='Cones Per Pack Characteristic',
        help="For consumer packs Verify sends packs per outer. This product characteristic holds the cones in one "
             "pack, for example 3PK; the first number in its value is used. Verify Products can override it.")
    verify_session = fields.Text(string='Verify Session', groups='base.group_system', copy=False)
    verify_last_heavy = fields.Selection([('snapshot', 'Job Snapshot'), ('qc', 'QC Details')],
                                         string='Last Long Request', copy=False)
    verify_last_sync = fields.Datetime(string='Last Verify Sync', readonly=True, copy=False)
    verify_last_seconds = fields.Float(string='Last Sync Duration (s)', digits=(16, 1), readonly=True, copy=False)
    verify_last_error = fields.Text(string='Last Verify Error', readonly=True, copy=False)

    def write(self, vals):
        if any(name in vals for name in CREDENTIAL_FIELDS):
            vals = dict(vals, verify_session=False)
        result = super().write(vals)
        if 'verify_enabled' in vals:
            self.env['res.users']._sync_verify_group_all()
        return result

    def _verify_source(self, budget=None):
        self.ensure_one()
        company = self.sudo()
        seconds = budget or company.verify_run_budget or DEFAULT_RUN_BUDGET
        clock = CallClock(company.verify_timeout or DEFAULT_TIMEOUT, time.monotonic() + seconds)
        return make_source(company.verify_method or 'portal', company.verify_login or '',
                           company.verify_password or '', company.verify_session or '', clock)

    def _verify_keep_session(self, source):
        self.ensure_one()
        state = source.state() or False
        if state != (self.sudo().verify_session or False):
            self.sudo().write({'verify_session': state})

    def _verify_to_utc(self, moment):
        self.ensure_one()
        if not isinstance(moment, datetime):
            return False
        zone = pytz.timezone(self.verify_tz or self.tz or 'UTC')
        return zone.localize(moment, is_dst=False).astimezone(pytz.utc).replace(tzinfo=None, microsecond=0)
