from odoo import models, fields, api, _
from odoo.exceptions import ValidationError

from .mes_standard_dictionaries import LIMIT_TYPES, check_limits, format_number, limit_bounds


class MesStandardSetting(models.Model):
    _name = 'mes.standard.setting'
    _inherit = ['mail.thread']
    _description = 'Standard Machine Setting'
    _order = 'workcenter_id, system_id, position_id, parameter_id, product_tmpl_id, id'

    workcenter_id = fields.Many2one('mrp.workcenter', string='Machine', required=True,
                                    ondelete='cascade', index=True, tracking=True)
    parameter_id = fields.Many2one('mes.standard.parameter', string='Parameter', required=True,
                                   ondelete='restrict', tracking=True)
    system_id = fields.Many2one(related='parameter_id.system_id', store=True, string='System')
    position_id = fields.Many2one('mes.standard.position', string='Position', ondelete='restrict',
                                  tracking=True)
    product_tmpl_id = fields.Many2one(
        'product.template', string='Only For Product', ondelete='cascade', tracking=True,
        help="Leave empty when the setting is the same for every product this machine makes.")
    attribute_value_ids = fields.Many2many(
        'product.attribute.value', string='Only For Characteristics',
        help="The setting applies only while the machine makes a product with all of these "
             "characteristics, for example Paper: Black. When several settings of the same parameter "
             "and position fit the product, the one naming the product and the most characteristics "
             "wins.")
    value_type = fields.Selection(related='parameter_id.value_type', string='Value Type')
    unit = fields.Char(related='parameter_id.unit', string='Unit')
    value_number = fields.Float(string='Setpoint', group_operator=False, tracking=True)
    value_text = fields.Char(string='Value', tracking=True)
    limit_type = fields.Selection([('default', 'Parameter Default')] + LIMIT_TYPES, string='Limits',
                                  required=True, default='default', tracking=True)
    limit_deviation = fields.Float(string='Plus Or Minus', group_operator=False, tracking=True)
    limit_min = fields.Float(string='From', group_operator=False, tracking=True)
    limit_max = fields.Float(string='To', group_operator=False, tracking=True)
    value_display = fields.Char(string='Standard Value', compute='_compute_displays')
    limits_display = fields.Char(string='Acceptable', compute='_compute_displays')
    condition_display = fields.Char(string='Applies To', compute='_compute_displays')
    limits_conflict = fields.Boolean(string='Setpoint Outside Limits', compute='_compute_displays',
                                     help="The setpoint itself is outside the acceptable range: the setpoint or "
                                          "the limits need correcting.")
    note = fields.Char(string='Note')
    active = fields.Boolean(string='Active', default=True)

    @api.depends('workcenter_id.name', 'parameter_id.name', 'position_id.name')
    def _compute_display_name(self):
        for setting in self:
            parts = (setting.workcenter_id.name, setting.parameter_id.name, setting.position_id.name)
            setting.display_name = ' · '.join(part for part in parts if part)

    @api.depends('value_number', 'value_text', 'value_type', 'unit', 'limit_type', 'limit_deviation',
                 'limit_min', 'limit_max', 'parameter_id.limit_type', 'parameter_id.limit_deviation',
                 'parameter_id.limit_min', 'parameter_id.limit_max', 'product_tmpl_id.name',
                 'attribute_value_ids.name', 'attribute_value_ids.attribute_id.name')
    def _compute_displays(self):
        for setting in self:
            setting.value_display = setting._format_value()
            setting.limits_display = setting._format_limits()
            setting.condition_display = setting._format_condition()
            bounds = setting._bounds()
            setting.limits_conflict = bool(bounds) and not bounds[0] <= setting.value_number <= bounds[1]

    def _format_value(self):
        if self.value_type == 'text':
            return self.value_text or ''
        return ' '.join(part for part in (format_number(self.value_number), self.unit) if part)

    def _bounds(self):
        if self.value_type != 'number':
            return None
        source = self.parameter_id if self.limit_type == 'default' else self
        return limit_bounds(source.limit_type, source.limit_deviation, source.limit_min,
                            source.limit_max, self.value_number)

    def _format_limits(self):
        bounds = self._bounds()
        if not bounds:
            return ''
        low, high = bounds
        text = f"{format_number(low)} – {format_number(high)}"
        return ' '.join(part for part in (text, self.unit) if part)

    def _format_condition(self):
        if not self._is_conditional():
            return _("All products")
        values = ', '.join(f"{value.attribute_id.name}: {value.name}" for value in self.attribute_value_ids)
        return ' · '.join(part for part in (self.product_tmpl_id.name, values) if part)

    def _is_conditional(self):
        return bool(self.product_tmpl_id or self.attribute_value_ids)

    def _specificity(self):
        return bool(self.product_tmpl_id), len(self.attribute_value_ids)

    def _applies_to(self, template, attribute_values):
        if self.product_tmpl_id and self.product_tmpl_id != template:
            return False
        return not (self.attribute_value_ids - attribute_values)

    def _condition_key(self):
        return (self.workcenter_id.id, self.parameter_id.id, self.position_id.id, self.product_tmpl_id.id,
                frozenset(self.attribute_value_ids.ids))

    @api.constrains('limit_type', 'limit_deviation', 'limit_min', 'limit_max')
    def _check_limits(self):
        for setting in self:
            if setting.limit_type != 'default':
                check_limits(setting, setting.limit_type, setting.limit_deviation, setting.limit_min,
                             setting.limit_max)

    @api.constrains('attribute_value_ids', 'product_tmpl_id')
    def _check_attribute_values(self):
        for setting in self:
            attributes = setting.attribute_value_ids.mapped('attribute_id')
            if len(attributes) != len(setting.attribute_value_ids):
                raise ValidationError(_("%s: choose only one value per characteristic.", setting.display_name))
            if setting.product_tmpl_id:
                foreign = attributes - setting.product_tmpl_id.attribute_line_ids.mapped('attribute_id')
                if foreign:
                    raise ValidationError(_(
                        "%(product)s has no characteristic %(attributes)s.",
                        product=setting.product_tmpl_id.display_name,
                        attributes=', '.join(foreign.mapped('name'))))

    @api.constrains('workcenter_id', 'parameter_id', 'position_id', 'product_tmpl_id', 'attribute_value_ids',
                    'active')
    def _check_unique_condition(self):
        for setting in self.filtered('active'):
            siblings = self.search([
                ('id', '!=', setting.id),
                ('workcenter_id', '=', setting.workcenter_id.id),
                ('parameter_id', '=', setting.parameter_id.id),
                ('position_id', '=', setting.position_id.id),
                ('product_tmpl_id', '=', setting.product_tmpl_id.id),
            ])
            if any(sibling._condition_key() == setting._condition_key() for sibling in siblings):
                raise ValidationError(_(
                    "%(setting)s already has a standard for %(condition)s.",
                    setting=setting.display_name, condition=setting.condition_display))
