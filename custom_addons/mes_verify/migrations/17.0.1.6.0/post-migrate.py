import logging

from odoo import api, SUPERUSER_ID

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    added = env['mes.defect']._ensure_form_defects()
    _logger.info("Added %s defect types found on the Verify consumer pack QC form: %s", len(added),
                 added.mapped('verify_code'))
    group = env.ref('mes_verify.group_mes_verify')
    Users = env['res.users'].with_context(active_test=False, mes_verify_group_sync=True)
    holders = Users.search([('groups_id', 'in', group.ids)])
    holders.write({'mes_verify_access': True})
    Users._sync_verify_group_all()
    hidden = holders.filtered(lambda user: group not in user.groups_id)
    if hidden:
        _logger.warning("VerifySystem Sync is off for the companies of %s: VerifySystem is hidden from them until "
                        "it is switched on in Settings.", hidden.mapped('login'))
