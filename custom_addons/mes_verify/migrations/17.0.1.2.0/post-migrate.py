def migrate(cr, version):
    cr.execute("""
        DELETE FROM mes_defect old
         WHERE old.verify_code IS NULL
           AND old.description = 'Created by VerifySystem sync 17.0.1.0'
           AND EXISTS (SELECT 1 FROM mes_defect catalog WHERE catalog.verify_code = old.name)
           AND NOT EXISTS (SELECT 1 FROM mes_production_qc_defect line WHERE line.defect_id = old.id)
    """)
