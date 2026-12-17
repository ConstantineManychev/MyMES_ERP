import logging

_logger = logging.getLogger(__name__)

LINE_TABLES = ('mes_performance_alarm', 'mes_performance_running', 'mes_performance_slowing')


def migrate(cr, version):
    marked = 0
    for table in LINE_TABLES:
        cr.execute(f"""
            UPDATE {table} AS line
               SET reason_set_manually = TRUE
              FROM mes_event AS event, mes_machine_performance AS doc, mrp_workcenter AS workcenter
             WHERE event.id = line.loss_id
               AND event.is_manual_stop
               AND doc.id = line.performance_id
               AND doc.state = 'draft'
               AND workcenter.id = doc.machine_id
               AND line.loss_id IS DISTINCT FROM workcenter.operator_stop_event_id
               AND line.reason_set_manually IS NOT TRUE
        """)
        marked += cr.rowcount
    _logger.info("MANUAL_REASONS_MARKED_IN_OPEN_SHIFTS | %s", marked)
