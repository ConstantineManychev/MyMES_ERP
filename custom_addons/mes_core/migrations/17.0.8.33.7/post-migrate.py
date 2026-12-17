import logging

from odoo import api, SUPERUSER_ID

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    released = env['mes.task']._release_stuck_help_requests()
    _logger.info("Released %s help requests stuck after a reopen: %s", len(released), released.mapped('name'))
