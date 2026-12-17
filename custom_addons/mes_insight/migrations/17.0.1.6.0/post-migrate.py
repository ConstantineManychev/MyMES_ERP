from odoo import api, SUPERUSER_ID


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    env['mes.event']._insight_default_roles()
    env['mes.insight.engine']._retire_ignored()
