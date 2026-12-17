from odoo import models, fields, api
from odoo.osv import expression
from odoo.tools import str2bool

ASSISTANT_PARAMETER = 'mes_insight.assistant_default'
ROLE_GROUPS = ('mes_core.group_mes_technician', 'mes_core.group_mes_manager')
SYNC_CONTEXT = 'mes_insight_assistant_sync'


class ResUsers(models.Model):
    _inherit = 'res.users'

    mes_assistant_access = fields.Selection([
        ('default', 'As In MES Settings'),
        ('allow', 'Shown'),
        ('deny', 'Hidden'),
    ], string='MES Assistant', default='default', required=True,
        help="Shown or hidden for this user whatever the MES setting says. The assistant is available only to "
             "MES technicians and managers.")
    mes_assistant_enabled = fields.Boolean(string='MES Assistant Available', compute='_compute_mes_assistant_enabled')

    def _compute_mes_assistant_enabled(self):
        group = self.env.ref('mes_insight.group_mes_ai_assistant', raise_if_not_found=False)
        for user in self:
            user.mes_assistant_enabled = bool(group) and group in user.groups_id

    @api.model
    def _mes_assistant_default(self):
        return str2bool(self.env['ir.config_parameter'].sudo().get_param(ASSISTANT_PARAMETER, 'True'))

    def _mes_assistant_wanted(self, default):
        self.ensure_one()
        if self.share or not self.active or self == self.env.ref('mes_insight.user_mes_assistant', False):
            return False
        if not any(self.has_group(role) for role in ROLE_GROUPS):
            return False
        if self.mes_assistant_access == 'deny':
            return False
        return self.mes_assistant_access == 'allow' or default

    def _mes_sync_assistant_access(self):
        group = self.env.ref('mes_insight.group_mes_ai_assistant', raise_if_not_found=False)
        if not group:
            return
        default = self._mes_assistant_default()
        bot = self.env['mes.insight.assistant'].sudo()._partner()
        Users = self.sudo().with_context(**{SYNC_CONTEXT: True})
        for user in Users.browse(self.ids):
            wanted = user._mes_assistant_wanted(default)
            has = group in user.groups_id
            if wanted and not has:
                user.write({'groups_id': [(4, group.id)]})
            elif has and not wanted:
                user.write({'groups_id': [(3, group.id)]})
                if bot:
                    self.env['discuss.channel.member'].sudo().search([
                        ('partner_id', '=', user.partner_id.id), ('is_pinned', '=', True),
                        ('channel_id.channel_type', '=', 'chat'),
                        ('channel_id.channel_member_ids.partner_id', '=', bot.id)]).write({'is_pinned': False})

    @api.model
    def _mes_sync_assistant_access_all(self):
        self.sudo().with_context(active_test=False).search([('share', '=', False)])._mes_sync_assistant_access()

    @api.model_create_multi
    def create(self, vals_list):
        users = super().create(vals_list)
        if not self.env.context.get(SYNC_CONTEXT):
            users._mes_sync_assistant_access()
        return users

    def write(self, vals):
        result = super().write(vals)
        if not self.env.context.get(SYNC_CONTEXT) and (
                'mes_assistant_access' in vals or 'active' in vals or 'share' in vals
                or any(key == 'groups_id' or key.startswith(('in_group_', 'sel_groups_')) for key in vals)):
            self._mes_sync_assistant_access()
        return result


class ResPartner(models.Model):
    _inherit = 'res.partner'

    @api.model
    def _mes_hidden_assistant_ids(self):
        assistant = self.env['mes.insight.assistant']
        partner = assistant.sudo()._partner()
        if partner and not assistant._allowed(self.env.user):
            return partner.ids
        return []

    @api.model
    def _get_mention_suggestions_domain(self, search):
        domain = super()._get_mention_suggestions_domain(search)
        hidden = self._mes_hidden_assistant_ids()
        return expression.AND([domain, [('id', 'not in', hidden)]]) if hidden else domain

    @api.model
    def im_search(self, name, limit=20, excluded_ids=None):
        return super().im_search(name, limit=limit,
                                 excluded_ids=list(excluded_ids or []) + self._mes_hidden_assistant_ids())

    @api.model
    def search_for_channel_invite(self, search_term, channel_id=None, limit=30):
        result = super().search_for_channel_invite(search_term, channel_id=channel_id, limit=limit)
        hidden = set(self._mes_hidden_assistant_ids())
        if hidden:
            kept = [partner for partner in result['partners'] if partner['id'] not in hidden]
            result = dict(result, partners=kept, count=result['count'] - (len(result['partners']) - len(kept)))
        return result


class ResGroups(models.Model):
    _inherit = 'res.groups'

    def write(self, vals):
        result = super().write(vals)
        if not self.env.context.get(SYNC_CONTEXT) and ('users' in vals or 'implied_ids' in vals):
            self.env['res.users']._mes_sync_assistant_access_all()
        return result
