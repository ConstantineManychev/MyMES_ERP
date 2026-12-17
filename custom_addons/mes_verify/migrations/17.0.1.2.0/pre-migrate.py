def column_exists(cr, table, column):
    cr.execute("SELECT 1 FROM information_schema.columns WHERE table_name = %s AND column_name = %s", (table, column))
    return bool(cr.fetchone())


def migrate(cr, version):
    if not column_exists(cr, 'mes_defect', 'verify_code'):
        return
    if not column_exists(cr, 'mes_production_qc_defect', 'verify_code'):
        cr.execute("ALTER TABLE mes_production_qc_defect ADD COLUMN verify_code varchar")
    cr.execute("""
        UPDATE mes_production_qc_defect line
           SET verify_code = defect.verify_code
          FROM mes_defect defect
         WHERE line.defect_id = defect.id
           AND defect.verify_code IS NOT NULL
           AND line.verify_code IS NULL
    """)
    cr.execute("""
        UPDATE mes_defect
           SET description = COALESCE(description, 'Created by VerifySystem sync 17.0.1.0')
         WHERE verify_code IS NOT NULL AND name = verify_code
    """)
    cr.execute("UPDATE mes_defect SET verify_code = NULL WHERE verify_code IS NOT NULL")
