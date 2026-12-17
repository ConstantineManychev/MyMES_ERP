import re

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError

SLOT_STATUSES = [
    ('ok', 'Matches Standard'),
    ('mismatch', 'Differs From Standard'),
    ('unknown', 'Not Verified'),
    ('empty', 'Nothing Installed'),
]


def normalize_part_number(text):
    return ''.join((text or '').split()).upper()


def part_number_set(standard, accepted):
    numbers = {normalize_part_number(standard)}
    numbers.update(normalize_part_number(part) for part in re.split(r'[,;\s]+', accepted or ''))
    numbers.discard('')
    return numbers


class MesStandardSlot(models.Model):
    _name = 'mes.standard.slot'
    _inherit = ['mail.thread']
    _description = 'Component Position On A Machine'
    _order = 'workcenter_id, system_id, component_type_id, position_id, id'

    workcenter_id = fields.Many2one('mrp.workcenter', string='Machine', required=True,
                                    ondelete='cascade', index=True, tracking=True)
    system_id = fields.Many2one('mes.standard.system', string='System', required=True,
                                ondelete='restrict', tracking=True)
    position_id = fields.Many2one('mes.standard.position', string='Position', ondelete='restrict',
                                  tracking=True)
    component_type_id = fields.Many2one('mes.standard.component.type', string='Component', required=True,
                                        ondelete='restrict', tracking=True)
    expected_part_number = fields.Char(string='Standard P/N', tracking=True,
                                       help="The part number that must be installed in this position.")
    accepted_part_numbers = fields.Char(
        string='Also Accepted P/N', tracking=True,
        help="Other part numbers that count as standard in this position because the part is physically the "
             "same, separated by commas.")
    description = fields.Char(string='Description', tracking=True)
    note = fields.Char(string='Note')
    active = fields.Boolean(string='Active', default=True)
    component_ids = fields.One2many('mes.machine.component', 'slot_id', string='Installed Components')
    current_component_id = fields.Many2one('mes.machine.component', string='Installed Now',
                                           compute='_compute_current_component', store=True)
    current_part_number = fields.Char(related='current_component_id.part_number', string='Installed P/N')
    current_serial_number = fields.Char(related='current_component_id.serial_number', string='S/N')
    current_installed_on = fields.Date(related='current_component_id.date_installed', string='Installed On')
    status = fields.Selection(SLOT_STATUSES, string='Status', compute='_compute_status', store=True,
                              help="Not Verified: the installed part number or the standard part number "
                                   "is not known yet.")

    @api.depends('workcenter_id.name', 'system_id.name', 'position_id.name', 'component_type_id.name')
    def _compute_display_name(self):
        for slot in self:
            parts = (slot.workcenter_id.name, slot.system_id.name, slot.position_id.name,
                     slot.component_type_id.name)
            slot.display_name = ' · '.join(part for part in parts if part)

    @api.depends('component_ids.date_removed', 'component_ids.date_installed')
    def _compute_current_component(self):
        for slot in self:
            installed = slot.component_ids.filtered(lambda component: not component.date_removed)
            slot.current_component_id = installed.sorted(
                lambda component: (component.date_installed or fields.Date.today(), component.id))[-1:]

    @api.depends('expected_part_number', 'accepted_part_numbers', 'current_component_id.part_number')
    def _compute_status(self):
        for slot in self:
            standard = slot._standard_part_numbers()
            installed = normalize_part_number(slot.current_component_id.part_number)
            if not slot.current_component_id:
                slot.status = 'empty'
            elif not normalize_part_number(slot.expected_part_number) or not installed:
                slot.status = 'unknown'
            else:
                slot.status = 'ok' if installed in standard else 'mismatch'

    def _standard_part_numbers(self):
        return part_number_set(self.expected_part_number, self.accepted_part_numbers)

    @api.constrains('workcenter_id', 'system_id', 'position_id', 'component_type_id', 'active')
    def _check_unique(self):
        for slot in self.filtered('active'):
            duplicate = self.search_count([
                ('id', '!=', slot.id),
                ('workcenter_id', '=', slot.workcenter_id.id),
                ('system_id', '=', slot.system_id.id),
                ('position_id', '=', slot.position_id.id),
                ('component_type_id', '=', slot.component_type_id.id),
            ])
            if duplicate:
                raise ValidationError(_("%s is already listed.", slot.display_name))


class MesMachineComponent(models.Model):
    _name = 'mes.machine.component'
    _description = 'Component Installed On A Machine'
    _order = 'workcenter_id, slot_id, date_removed desc, date_installed desc, id desc'

    slot_id = fields.Many2one('mes.standard.slot', string='Position On Machine', required=True,
                              ondelete='cascade', index=True)
    workcenter_id = fields.Many2one(related='slot_id.workcenter_id', store=True, index=True, string='Machine')
    system_id = fields.Many2one(related='slot_id.system_id', store=True, string='System')
    position_id = fields.Many2one(related='slot_id.position_id', store=True, string='Position')
    component_type_id = fields.Many2one(related='slot_id.component_type_id', store=True, string='Component')
    expected_part_number = fields.Char(related='slot_id.expected_part_number', string='Standard P/N')
    part_number = fields.Char(string='P/N')
    serial_number = fields.Char(string='S/N')
    description = fields.Char(string='Description')
    date_installed = fields.Date(string='Installed On', default=fields.Date.context_today)
    date_removed = fields.Date(string='Removed On')
    is_current = fields.Boolean(string='Installed Now', compute='_compute_is_current', store=True)
    matches_standard = fields.Boolean(string='Matches Standard', compute='_compute_matches_standard')
    note = fields.Char(string='Note')

    @api.depends('slot_id.display_name', 'serial_number', 'part_number')
    def _compute_display_name(self):
        for component in self:
            label = component.serial_number or component.part_number or _("unknown part")
            component.display_name = f"{component.slot_id.display_name} · {label}"

    @api.depends('date_removed')
    def _compute_is_current(self):
        for component in self:
            component.is_current = not component.date_removed

    @api.depends('part_number', 'slot_id.expected_part_number', 'slot_id.accepted_part_numbers')
    def _compute_matches_standard(self):
        for component in self:
            installed = normalize_part_number(component.part_number)
            component.matches_standard = bool(installed) and installed in component.slot_id._standard_part_numbers()

    @api.constrains('date_installed', 'date_removed')
    def _check_dates(self):
        for component in self:
            if component.date_installed and component.date_removed \
                    and component.date_removed < component.date_installed:
                raise ValidationError(_("%s: it cannot be removed before it was installed.",
                                        component.display_name))

    @api.model_create_multi
    def create(self, vals_list):
        components = super().create(vals_list)
        today = fields.Date.context_today(self)
        for component in components.filtered('is_current'):
            removal = component.date_installed or today
            previous = component.slot_id.component_ids.filtered(
                lambda other: other != component and other.is_current)
            for other in previous:
                other.date_removed = max(removal, other.date_installed or removal)
        return components
