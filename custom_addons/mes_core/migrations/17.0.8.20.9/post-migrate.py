import logging
from datetime import timedelta

from odoo import api, SUPERUSER_ID

_logger = logging.getLogger(__name__)

LINE_TABLES = ('mes_performance_alarm', 'mes_performance_running', 'mes_performance_slowing')
MATCH_TOLERANCE = timedelta(seconds=90)


def mark_reasons_only_people_pick(cr):
    marked = 0
    for table in LINE_TABLES:
        cr.execute(f"""
            UPDATE {table} AS line
               SET reason_set_manually = TRUE
              FROM mes_event AS event
             WHERE event.id = line.loss_id
               AND event.is_manual_stop
               AND event.default_event_tag_type IS NULL
               AND NOT EXISTS (SELECT 1 FROM mes_signal_event AS signal WHERE signal.event_id = event.id)
               AND line.reason_set_manually IS NOT TRUE
        """)
        marked += cr.rowcount
    return marked


def reapply_queued_kiosk_choices(env):
    Pending = env['mes.pending.comment'].sudo()
    reasons = comments = 0
    for record in Pending.search([('applied', '=', True), '|', ('new_event_id', '!=', False),
                                  ('comment', '!=', False)], order='event_time'):
        target = Pending._find_target(record.machine_id, record.event_time, MATCH_TOLERANCE)
        if not target:
            continue
        values = {}
        new_event = record.new_event_id
        if (new_event and new_event.is_manual_stop and target.loss_id.is_manual_stop
                and target.loss_id != new_event and not target.reason_set_manually):
            values.update({'loss_id': new_event.id, 'reason_set_manually': True})
            reasons += 1
        if record.comment and not target.comment:
            values['comment'] = record.comment
            comments += 1
        if values:
            target.write(values)
    return reasons, comments


def migrate(cr, version):
    marked = mark_reasons_only_people_pick(cr)
    env = api.Environment(cr, SUPERUSER_ID, {})
    reasons, comments = reapply_queued_kiosk_choices(env)
    _logger.info("MANUAL_REASONS_RECOVERED | marked existing: %s | reasons restored from kiosk queue: %s"
                 " | comments restored from kiosk queue: %s", marked, reasons, comments)
