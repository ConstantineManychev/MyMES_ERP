from odoo import Command, api, fields, models
from odoo.addons.base.models.res_users import is_reified_group

VERIFY_GROUP = 'mes_verify.group_mes_verify'
SYNC_CONTEXT = 'mes_verify_group_sync'
SYNC_FIELDS = {'mes_verify_access', 'company_ids', 'groups_id'}


class ResUsers(models.Model):
    _inherit = 'res.users'

    mes_verify_access = fields.Boolean(
        string='VerifySystem', copy=False,
        help="Shows VerifySystem data to this user: packing reports, packing waste, packed OEE, packing defects "
             "and the Verify menus. It takes effect while VerifySystem Sync is on in Settings for one of the "
             "user's companies.")
    mes_verify_visible = fields.Boolean(string='VerifySystem Shown', compute='_compute_mes_verify_visible')

    @api.depends('groups_id')
    def _compute_mes_verify_visible(self):
        group = self.env.ref(VERIFY_GROUP, raise_if_not_found=False)
        for user in self:
            user.mes_verify_visible = bool(group) and group in user.sudo().groups_id

    @api.model_create_multi
    def create(self, vals_list):
        users = super().create(vals_list)
        if not self.env.context.get(SYNC_CONTEXT):
            users._sync_verify_group()
        return users

    def write(self, vals):
        result = super().write(vals)
        touches_access = SYNC_FIELDS.intersection(vals) or any(is_reified_group(name) for name in vals)
        if touches_access and not self.env.context.get(SYNC_CONTEXT):
            self._sync_verify_group()
        return result

    def _verify_should_see(self):
        self.ensure_one()
        return self.mes_verify_access and any(self.company_ids.mapped('verify_enabled'))

    def _sync_verify_group(self):
        group = self.env.ref(VERIFY_GROUP, raise_if_not_found=False)
        if not group:
            return
        users = self.sudo().with_context(active_test=False, **{SYNC_CONTEXT: True})
        grant = users.filtered(lambda user: user._verify_should_see() and group not in user.groups_id)
        revoke = users.filtered(lambda user: not user._verify_should_see() and group in user.groups_id)
        if grant:
            grant.write({'groups_id': [Command.link(group.id)]})
        if revoke:
            revoke.write({'groups_id': [Command.unlink(group.id)]})

    @api.model
    def _verify_access_users(self):
        return self.sudo().search([('mes_verify_access', '=', True)])

    @api.model
    def _sync_verify_group_all(self):
        group = self.env.ref(VERIFY_GROUP, raise_if_not_found=False)
        if not group:
            return
        self.sudo().with_context(active_test=False).search(
            ['|', ('mes_verify_access', '=', True), ('groups_id', 'in', group.ids)])._sync_verify_group()
