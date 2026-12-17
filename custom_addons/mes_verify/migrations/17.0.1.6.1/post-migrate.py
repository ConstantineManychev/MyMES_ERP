from odoo.addons.mes_verify.models.mrp_workcenter import PACKING_FIELDS


def migrate(cr, version):
    for name in PACKING_FIELDS:
        cr.execute(f'UPDATE mrp_workcenter SET "{name}" = 0 WHERE "{name}" IS NULL')
