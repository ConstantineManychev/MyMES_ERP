def migrate(cr, version):
    cr.execute("""
        UPDATE mes_planned_downtime
           SET started_at = date_start
         WHERE origin IN ('kiosk', 'workcenter', 'dashboard')
           AND started_at IS NULL
           AND date_start IS NOT NULL
    """)
