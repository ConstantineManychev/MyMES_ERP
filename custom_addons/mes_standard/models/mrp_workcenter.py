from markupsafe import Markup

from odoo import models, fields, _

STATUS_CLASSES = {
    'ok': 'text-success',
    'mismatch': 'text-danger fw-bold',
    'unknown': 'text-warning',
    'empty': 'text-muted',
}


class MrpWorkcenter(models.Model):
    _inherit = 'mrp.workcenter'

    standard_setting_ids = fields.One2many('mes.standard.setting', 'workcenter_id', string='Standard Settings')
    standard_slot_ids = fields.One2many('mes.standard.slot', 'workcenter_id', string='Standard Components')
    standard_now_html = fields.Html(string='Standard For The Current Product',
                                    compute='_compute_standard_now_html', sanitize=False)

    def _compute_standard_now_html(self):
        for workcenter in self:
            workcenter.standard_now_html = workcenter._standard_html() if workcenter.id else False

    def _has_machine_standard(self):
        self.ensure_one()
        domain = [('workcenter_id', '=', self.id)]
        return bool(self.env['mes.standard.setting'].sudo().search_count(domain, limit=1)
                    or self.env['mes.standard.slot'].sudo().search_count(domain, limit=1))

    def _standard_settings_for(self, product):
        self.ensure_one()
        settings = self.env['mes.standard.setting'].sudo().search([('workcenter_id', '=', self.id)])
        template = product.product_tmpl_id
        attribute_values = product.product_template_attribute_value_ids.product_attribute_value_id
        chosen = {}
        for setting in settings:
            if not setting._applies_to(template, attribute_values):
                continue
            key = (setting.parameter_id.id, setting.position_id.id)
            rank = setting._specificity()
            best = chosen.get(key)
            if not best or rank > best[0]:
                chosen[key] = (rank, setting, False)
            elif rank == best[0]:
                chosen[key] = (rank, best[1], True)
        order = {setting_id: index for index, setting_id in enumerate(settings.ids)}
        picked = sorted(chosen.values(), key=lambda item: order[item[1].id])
        hidden = 0 if product else len(settings.filtered(lambda setting: setting._is_conditional()))
        return [(setting, ambiguous) for _rank, setting, ambiguous in picked], hidden

    def _standard_snapshot(self, product=None):
        self.ensure_one()
        workcenter = self.sudo()
        if product is None:
            product = workcenter.current_product_id
        picked, hidden = workcenter._standard_settings_for(product)
        statuses = dict(self.env['mes.standard.slot']._fields['status']._description_selection(self.env))
        slots = self.env['mes.standard.slot'].sudo().search([('workcenter_id', '=', self.id)])
        return {
            'product': product.display_name or '',
            'product_known': bool(product),
            'conditional_hidden': hidden,
            'settings': [{
                'id': setting.id,
                'system': setting.system_id.name,
                'position': setting.position_id.name or '',
                'parameter': setting.parameter_id.name,
                'value': setting.value_display or '',
                'limits': setting.limits_display or '',
                'conflict': setting.limits_conflict,
                'condition': setting.condition_display if setting._is_conditional() else '',
                'ambiguous': ambiguous,
                'note': setting.note or '',
            } for setting, ambiguous in picked],
            'components': [{
                'id': slot.id,
                'system': slot.system_id.name,
                'position': slot.position_id.name or '',
                'component': slot.component_type_id.name,
                'description': slot.description or '',
                'expected': slot.expected_part_number or '',
                'accepted': slot.accepted_part_numbers or '',
                'installed': slot.current_part_number or '',
                'serial': slot.current_serial_number or '',
                'status': slot.status,
                'status_label': statuses.get(slot.status, ''),
                'note': slot.note or '',
            } for slot in slots],
        }

    def _standard_html(self, product=None):
        self.ensure_one()
        snapshot = self._standard_snapshot(product)
        if not snapshot['settings'] and not snapshot['components']:
            return Markup('<p class="text-muted">%s</p>') % _("No standard is set for this machine yet.")
        parts = [self._standard_html_product(snapshot)]
        if snapshot['settings']:
            parts.append(self._standard_html_settings(snapshot['settings']))
        if snapshot['components']:
            parts.append(self._standard_html_components(snapshot['components']))
        return Markup('').join(parts)

    def _standard_html_product(self, snapshot):
        if snapshot['product_known']:
            return Markup('<p><strong>%s</strong> %s</p>') % (_("Product:"), snapshot['product'])
        message = _("The current product is not known, so only the settings shared by every product are shown.")
        if snapshot['conditional_hidden']:
            message = _("The current product is not known, so only the settings shared by every product are "
                        "shown; %s product-specific settings are hidden.", snapshot['conditional_hidden'])
        return Markup('<p class="text-warning">%s</p>') % message

    def _standard_html_settings(self, rows):
        head = Markup(
            '<thead><tr><th>%s</th><th>%s</th><th>%s</th><th>%s</th><th>%s</th></tr></thead>'
        ) % (_("Position"), _("Parameter"), _("Standard"), _("Acceptable"), _("Applies To"))
        body = []
        system = None
        for row in rows:
            if row['system'] != system:
                system = row['system']
                body.append(Markup('<tr class="table-light"><th colspan="5">%s</th></tr>') % system)
            condition = row['condition']
            if row['ambiguous']:
                condition = _("%s (several settings fit this product)", condition)
            limits = row['limits']
            if row['conflict']:
                limits = Markup('<span class="text-warning fw-bold">%s</span><br/><small class="text-warning">%s</small>') % (
                    limits, _("The setpoint is outside this range."))
            body.append(Markup('<tr><td>%s</td><td>%s</td><td><strong>%s</strong></td><td>%s</td><td>%s</td></tr>') % (
                row['position'], row['parameter'], row['value'], limits, condition))
        return Markup('<h5>%s</h5><table class="table table-sm o_mes_standard_table">%s<tbody>%s</tbody></table>') % (
            _("Settings"), head, Markup('').join(body))

    def _standard_html_components(self, rows):
        head = Markup(
            '<thead><tr><th>%s</th><th>%s</th><th>%s</th><th>%s</th><th>%s</th><th>%s</th></tr></thead>'
        ) % (_("Component"), _("Position"), _("Standard P/N"), _("Installed P/N"), _("S/N"), _("Status"))
        body = []
        system = None
        for row in rows:
            if row['system'] != system:
                system = row['system']
                body.append(Markup('<tr class="table-light"><th colspan="6">%s</th></tr>') % system)
            expected = row['expected']
            if row['accepted']:
                expected = Markup('%s<br/><small class="text-muted">%s</small>') % (
                    expected, _("also %s", row['accepted']))
            body.append(Markup(
                '<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td class="%s">%s</td></tr>'
            ) % (row['component'], row['position'], expected, row['installed'], row['serial'],
                 STATUS_CLASSES.get(row['status'], ''), row['status_label']))
        return Markup('<h5>%s</h5><table class="table table-sm o_mes_standard_table">%s<tbody>%s</tbody></table>') % (
            _("Components"), head, Markup('').join(body))

    def action_open_standard_preview(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _("Standard By Product"),
            'res_model': 'mes.standard.preview',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_workcenter_id': self.id,
                'default_product_id': self.current_product_id.id,
            },
        }
