import json

from odoo import _, fields, models
from odoo.exceptions import UserError

from .mes_report_registry import REPORTS, SKIPPED_FIELDS, WIZARD_DATE_FIELDS, report_for_wizard


class MesReportBaseWizard(models.TransientModel):
    _inherit = 'mes.report.base.wizard'

    def _mailing_params(self):
        self.ensure_one()
        values = {}
        for name, field in self._fields.items():
            if name in SKIPPED_FIELDS or name in WIZARD_DATE_FIELDS or field.type == 'one2many':
                continue
            if field.compute and not field.store or field.related:
                continue
            if field.groups and not self.user_has_groups(field.groups):
                continue
            value = self[name]
            if field.type == 'many2one':
                values[name] = value.id or False
            elif field.type == 'many2many':
                values[name] = value.ids
            elif field.type in ('date', 'datetime'):
                values[name] = fields.Datetime.to_string(value) if value else False
            else:
                values[name] = value
        return values

    def action_mailing_save(self):
        self.ensure_one()
        report_type = report_for_wizard(self._name)
        if not report_type:
            raise UserError(_("This report cannot be mailed."))
        params = json.dumps(self._mailing_params(), sort_keys=True)
        Item = self.env['mes.report.mailing.item']
        item = Item.browse(self.env.context.get('mailing_item_id')).exists()
        if item:
            item.write({'params': params})
        else:
            item = Item.create({
                'name': REPORTS[report_type]['label'],
                'report_type': report_type,
                'params': params,
            })
        return {
            'type': 'ir.actions.act_window',
            'name': _("Report For Mailings"),
            'res_model': 'mes.report.mailing.item',
            'res_id': item.id,
            'view_mode': 'form',
            'target': 'current',
        }
