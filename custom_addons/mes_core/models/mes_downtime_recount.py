import logging
from datetime import timedelta

from odoo import models, fields, api

_logger = logging.getLogger(__name__)

RECOUNT_BATCH = 20
COUNT_TIME_FORMAT = '%Y-%m-%d %H:%M:%S.%f'


class MesMachinePerformance(models.Model):
    _inherit = 'mes.machine.performance'

    recount_queued = fields.Boolean(
        string='Recount Queued', readonly=True, copy=False, index=True,
        help="Planned downtime inside this closed shift changed; its counts are recalculated in the background.")

    @api.model
    def _queue_recount(self, workcenter, start, end):
        if not workcenter or not start or not end or end <= start:
            return self.browse()
        docs = self.sudo().search([
            ('machine_id', '=', workcenter.id),
            ('state', '=', 'done'),
            ('recount_queued', '=', False),
            ('date', '>=', (start - timedelta(days=1)).date()),
            ('date', '<=', (end + timedelta(days=1)).date()),
        ]).filtered(lambda doc: doc._shift_overlaps(start, end))
        if docs:
            docs.write({'recount_queued': True})
        return docs

    def _recount_after_downtime_change(self):
        self.ensure_one()
        machine_settings = self.machine_id.machine_settings_id
        if machine_settings and self.state == 'done':
            start_local, end_local = self._get_local_shift_times()
            self.production_ids.unlink()
            self.rejection_ids.unlink()
            self._process_telemetry_counts(machine_settings, start_local.strftime(COUNT_TIME_FORMAT),
                                           end_local.strftime(COUNT_TIME_FORMAT))
            self._fill_login_counts()
        self.write({'recount_queued': False})

    @api.model
    def cron_recount_after_downtime_change(self):
        docs = self.sudo().search([('recount_queued', '=', True)], order='date desc, id desc',
                                  limit=RECOUNT_BATCH)
        for doc in docs:
            try:
                doc._recount_after_downtime_change()
                self.env.cr.commit()
            except Exception:
                self.env.cr.rollback()
                self.env.invalidate_all()
                _logger.exception("DOWNTIME_RECOUNT_FAIL | Doc: %s", doc.id)
                doc.write({'recount_queued': False})
                self.env.cr.commit()
