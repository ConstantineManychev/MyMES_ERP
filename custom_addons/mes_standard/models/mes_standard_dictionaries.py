from odoo import models, fields, api, _
from odoo.exceptions import ValidationError

LIMIT_TYPES = [
    ('none', 'No Limits'),
    ('deviation', 'Plus Or Minus'),
    ('range', 'Fixed Range'),
]


def format_number(value):
    text = f"{value:.3f}".rstrip('0').rstrip('.')
    return '0' if text in ('', '-0') else text


def limit_bounds(limit_type, deviation, low, high, target):
    if limit_type == 'deviation':
        return target - deviation, target + deviation
    if limit_type == 'range':
        return low, high
    return None


def check_limits(record, limit_type, deviation, low, high):
    if limit_type == 'deviation' and deviation < 0:
        raise ValidationError(_("%s: the plus or minus value cannot be negative.", record.display_name))
    if limit_type == 'range' and low > high:
        raise ValidationError(_("%s: the range must start below its end.", record.display_name))


class MesStandardSystem(models.Model):
    _name = 'mes.standard.system'
    _description = 'Machine System'
    _order = 'sequence, name'

    name = fields.Char(string='System', required=True)
    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(string='Active', default=True)

    _sql_constraints = [
        ('name_uniq', 'unique(name)', 'This system already exists.'),
    ]


class MesStandardPosition(models.Model):
    _name = 'mes.standard.position'
    _description = 'Position On A Machine'
    _order = 'sequence, name'

    name = fields.Char(string='Position', required=True)
    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(string='Active', default=True)

    _sql_constraints = [
        ('name_uniq', 'unique(name)', 'This position already exists.'),
    ]


class MesStandardComponentType(models.Model):
    _name = 'mes.standard.component.type'
    _description = 'Component Type'
    _order = 'sequence, name'

    name = fields.Char(string='Component Type', required=True)
    system_id = fields.Many2one('mes.standard.system', string='System', ondelete='set null')
    sequence = fields.Integer(string='Sequence', default=10)
    active = fields.Boolean(string='Active', default=True)

    _sql_constraints = [
        ('name_uniq', 'unique(name)', 'This component type already exists.'),
    ]


class MesStandardParameter(models.Model):
    _name = 'mes.standard.parameter'
    _description = 'Setting Parameter'
    _order = 'system_id, sequence, name'

    name = fields.Char(string='Parameter', required=True)
    system_id = fields.Many2one('mes.standard.system', string='System', required=True,
                                ondelete='restrict')
    sequence = fields.Integer(string='Sequence', default=10)
    value_type = fields.Selection([
        ('number', 'Number'),
        ('text', 'Text'),
    ], string='Value Type', required=True, default='number',
        help="Number: a setpoint such as a temperature or a pressure. Text: a name or a code such as "
             "a vision program.")
    unit = fields.Char(string='Unit')
    limit_type = fields.Selection(LIMIT_TYPES, string='Default Limits', required=True, default='none',
                                  help="Used by every machine setting of this parameter that does not "
                                       "set its own limits. Plus Or Minus is counted from the "
                                       "machine's setpoint; Fixed Range is the same for every machine.")
    limit_deviation = fields.Float(string='Plus Or Minus', group_operator=False)
    limit_min = fields.Float(string='From', group_operator=False)
    limit_max = fields.Float(string='To', group_operator=False)
    setting_count = fields.Integer(string='Machine Settings', compute='_compute_setting_count')
    active = fields.Boolean(string='Active', default=True)

    _sql_constraints = [
        ('system_name_uniq', 'unique(system_id, name)', 'This parameter already exists in the system.'),
    ]

    @api.constrains('limit_type', 'limit_deviation', 'limit_min', 'limit_max')
    def _check_limits(self):
        for parameter in self:
            check_limits(parameter, parameter.limit_type, parameter.limit_deviation,
                         parameter.limit_min, parameter.limit_max)

    def _compute_setting_count(self):
        counts = dict(self.env['mes.standard.setting']._read_group(
            [('parameter_id', 'in', self.ids)], ['parameter_id'], ['__count']))
        for parameter in self:
            parameter.setting_count = counts.get(parameter, 0)

    def action_open_settings(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _("Machine Settings: %s", self.name),
            'res_model': 'mes.standard.setting',
            'view_mode': 'tree,form',
            'domain': [('parameter_id', '=', self.id)],
            'context': {'default_parameter_id': self.id},
        }
