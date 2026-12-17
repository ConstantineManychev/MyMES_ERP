import logging
from datetime import datetime

from odoo import api, SUPERUSER_ID

_logger = logging.getLogger(__name__)

MERGE_CHAINS = """
    WITH ordered AS (
        SELECT slot.id, slot.rule_id, slot.machine_id, slot.start_time, slot.end_time,
               MAX(slot.end_time) OVER (PARTITION BY slot.rule_id, slot.machine_id ORDER BY slot.start_time, slot.id
                                        ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS reached
          FROM mes_flat_downtime AS slot
          JOIN mes_planned_downtime AS rule ON rule.id = slot.rule_id
         WHERE rule.rule_type = 'weekly'
    ), chained AS (
        SELECT ordered.*,
               SUM(CASE WHEN reached IS NOT NULL AND start_time <= reached THEN 0 ELSE 1 END)
                   OVER (PARTITION BY rule_id, machine_id ORDER BY start_time, id) AS chain
          FROM ordered
    ), bounds AS (
        SELECT rule_id, machine_id, chain, MIN(id) AS keep_id,
               MIN(start_time) AS chain_start, MAX(end_time) AS chain_end
          FROM chained
         GROUP BY rule_id, machine_id, chain
        HAVING COUNT(*) > 1
    ), widened AS (
        UPDATE mes_flat_downtime AS slot
           SET start_time = bounds.chain_start, end_time = bounds.chain_end
          FROM bounds
         WHERE slot.id = bounds.keep_id
        RETURNING slot.id
    )
    DELETE FROM mes_flat_downtime AS slot
     USING chained, bounds
     WHERE slot.id = chained.id
       AND chained.rule_id = bounds.rule_id
       AND chained.machine_id = bounds.machine_id
       AND chained.chain = bounds.chain
       AND slot.id <> bounds.keep_id
"""


def _has_column(cr, table, column):
    cr.execute("SELECT 1 FROM information_schema.columns WHERE table_name = %s AND column_name = %s",
               (table, column))
    return bool(cr.fetchone())


def _copy_active_period(cr, tz_name):
    if not _has_column(cr, 'mes_planned_downtime', 'valid_from'):
        return
    cr.execute("""
        UPDATE mes_planned_downtime
           SET active_from = (valid_from::timestamp AT TIME ZONE %s) AT TIME ZONE 'UTC'
         WHERE valid_from IS NOT NULL AND active_from IS NULL
    """, (tz_name,))
    cr.execute("""
        UPDATE mes_planned_downtime
           SET active_until = ((valid_to + 1)::timestamp AT TIME ZONE %s) AT TIME ZONE 'UTC'
         WHERE valid_to IS NOT NULL AND active_until IS NULL
    """, (tz_name,))


def _bound_archived(cr, now):
    cr.execute("""
        UPDATE mes_planned_downtime AS rule
           SET active_until = LEAST(%s, COALESCE(
               (SELECT MAX(slot.end_time) FROM mes_flat_downtime AS slot WHERE slot.rule_id = rule.id),
               rule.write_date))
         WHERE rule.active IS NOT TRUE
           AND rule.rule_type = 'weekly'
           AND rule.active_until IS NULL
           AND (rule.active_from IS NULL OR rule.active_from < LEAST(%s, COALESCE(
               (SELECT MAX(slot.end_time) FROM mes_flat_downtime AS slot WHERE slot.rule_id = rule.id),
               rule.write_date)))
    """, (now, now))
    cr.execute("""
        DELETE FROM mes_flat_downtime AS slot
         USING mes_planned_downtime AS rule
         WHERE rule.id = slot.rule_id
           AND rule.active IS NOT TRUE
           AND rule.rule_type = 'weekly'
           AND slot.start_time >= %s
    """, (now,))
    removed = cr.rowcount
    cr.execute("""
        UPDATE mes_flat_downtime AS slot
           SET end_time = %s
          FROM mes_planned_downtime AS rule
         WHERE rule.id = slot.rule_id
           AND rule.active IS NOT TRUE
           AND rule.rule_type = 'weekly'
           AND slot.start_time < %s
           AND slot.end_time > %s
    """, (now, now, now))
    return removed, cr.rowcount


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    Rule = env['mes.planned.downtime'].with_context(active_test=False)
    now = datetime.utcnow().replace(microsecond=0)
    tz_name = Rule._schedule_tz().zone

    _copy_active_period(cr, tz_name)
    cr.execute(MERGE_CHAINS)
    merged = cr.rowcount
    cr.execute("UPDATE mes_flat_downtime SET occurrence_start = start_time WHERE occurrence_start IS NULL")
    cr.execute("""
        UPDATE mes_flat_downtime AS slot
           SET kind = rule.rule_type
          FROM mes_planned_downtime AS rule
         WHERE rule.id = slot.rule_id
           AND slot.kind IS DISTINCT FROM rule.rule_type
    """)
    removed, clipped = _bound_archived(cr, now)
    env.invalidate_all()

    weekly = Rule.search([('rule_type', '=', 'weekly'), ('active', '=', True)])
    horizon = Rule._slot_horizon_utc()
    for rule in weekly:
        rule._sync_slots(from_utc=now, until_utc=horizon)
    _logger.info("PLANNED_DOWNTIME_MIGRATED | tz=%s | merged_pieces=%s | archived_removed=%s | archived_clipped=%s "
                 "| weekly_synced=%s", tz_name, merged, removed, clipped, len(weekly))
