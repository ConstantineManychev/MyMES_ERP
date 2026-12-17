import re

from odoo import models, fields, api

IGNORE_PATTERN = re.compile(
    r'bobbin change|production (start|finish|end)|empty mode|tech(nician)? work|format change|changeover|'
    r'\bbreak\b|lunch|meeting|training|samples?\b', re.IGNORECASE)
ROUTINE_PATTERN = re.compile(r'clean|bobbin empty|maintenance|operation mode', re.IGNORECASE)


class MesEvent(models.Model):
    _inherit = 'mes.event'

    insight_role = fields.Selection([
        ('problem', 'Problem'),
        ('routine', 'Routine, Only When Frequent'),
        ('ignore', 'Not A Problem'),
    ], string='In Insights', default='problem', required=True, index=True,
        help="Problem: judged like any fault. Routine: cleaning and similar planned work, judged only when it "
             "happens more often per run hour than the routine limit in the MES settings. Not A Problem: bobbin "
             "change, production start and the like, never shown as a problem or a change.")

    @api.model
    def _insight_default_roles(self):
        events = self.with_context(active_test=False).search([('insight_role', '=', 'problem')])
        for event in events:
            name = event.complete_name or event.name or ''
            if event.exclude_from_anomalies or IGNORE_PATTERN.search(name):
                event.insight_role = 'ignore'
            elif ROUTINE_PATTERN.search(name):
                event.insight_role = 'routine'

    @api.model
    def _insight_roles(self):
        events = self.sudo().with_context(active_test=False).search(
            ['|', ('exclude_from_anomalies', '=', True), ('insight_role', '!=', 'problem')])
        ignored = set(events.filtered(lambda event: event.exclude_from_anomalies or event.insight_role == 'ignore').ids)
        routine = set(events.filtered(lambda event: event.insight_role == 'routine').ids) - ignored
        return ignored, routine
