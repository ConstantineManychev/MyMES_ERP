from odoo import models

from .mrp_workcenter import VERIFY_GROUP


class MesSupervisorBoard(models.AbstractModel):
    _inherit = 'mes.supervisor.board'

    def _card(self, machine, tasks, processes=None):
        card = super()._card(machine, tasks, processes)
        if not self.env.user.has_group(VERIFY_GROUP):
            return dict(card, verify_linked=False)
        card.update({
            'verify_linked': bool(machine.verify_line_ids),
            'packed_oee': machine.current_packed_oee,
            'packing_waste_pct': machine.current_packing_waste_pct,
            'packed': machine.current_packed,
        })
        return card
