import base64

from odoo import models, fields, _
from odoo.exceptions import UserError

from .xlsx_reader import read_xlsx_sheets
from ..models.mes_machine_component import normalize_part_number

PROFILE_COLUMNS = {
    'title': 'machine',
    'system': 'system',
    'position name': 'position',
    'item name': 'component',
    'item description': 'description',
    'p/n': 'part_number',
    's/n': 'serial_number',
}
METRIC_COLUMNS = {
    'title': 'machine',
    'system': 'system',
    'metricname': 'parameter',
    'location': 'position',
    'metricvalue': 'value',
    'unit': 'unit',
}
PROFILE_REQUIRED = {'machine', 'system', 'position', 'component', 'part_number'}
METRIC_REQUIRED = {'machine', 'system', 'parameter', 'position', 'value'}
EMPTY_MARKERS = {'', 'n/a', 'na', '-', 'none'}
HEADER_SEARCH_ROWS = 5


def clean(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return ' '.join(str(value).split())


def meaningful(value):
    text = clean(value)
    return '' if text.lower() in EMPTY_MARKERS else text


def parameter_name(metric):
    return ' '.join(word for word in clean(metric).split() if not word.isdigit())


def as_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(clean(value).replace(',', '.'))
    except ValueError:
        return None


def match_header(row, columns, required):
    names = [clean(cell).lower() for cell in row]
    mapping = {columns[name]: index for index, name in enumerate(names) if name in columns}
    return mapping if required <= set(mapping) else None


class ImportReport:

    def __init__(self):
        self.counts = {}
        self.skipped = []
        self.unknown_machines = set()

    def add(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1

    def skip(self, sheet, row_number, reason):
        self.skipped.append((sheet, row_number, reason))


class MesStandardImport(models.TransientModel):
    _name = 'mes.standard.import'
    _description = 'Import Machine Standards From Excel'

    file = fields.Binary(string='Excel File', required=True)
    filename = fields.Char(string='File Name')
    use_installed_as_standard = fields.Boolean(
        string='Installed P/N Is The Standard', default=True,
        help="Set each position's standard P/N to the P/N found in the file. Turn it off when the file "
             "lists what is installed and the standard is kept in Odoo.")
    state = fields.Selection([('draft', 'Draft'), ('done', 'Done')], string='State', default='draft')
    result = fields.Text(string='Result', readonly=True)

    def action_import(self):
        self.ensure_one()
        sheets = self._read_sheets()
        report = ImportReport()
        context = self._lookup_context()
        handled = False
        for title, rows in sheets:
            for header_index, header in enumerate(rows[:HEADER_SEARCH_ROWS]):
                profile = match_header(header, PROFILE_COLUMNS, PROFILE_REQUIRED)
                metrics = None if profile else match_header(header, METRIC_COLUMNS, METRIC_REQUIRED)
                if not profile and not metrics:
                    continue
                handled = True
                handler = self._import_profile_row if profile else self._import_metric_row
                mapping = profile or metrics
                for row_number, row in enumerate(rows[header_index + 1:], start=header_index + 2):
                    record = {key: row[index] if index < len(row) else None for key, index in mapping.items()}
                    if any(clean(value) for value in record.values()):
                        handler(context, report, title, row_number, record)
                break
        if not handled:
            raise UserError(_(
                "No sheet in this file has the expected columns. Component sheets need Title, System, "
                "Position Name, Item Name and P/N; setting sheets need Title, System, MetricName, "
                "Location and MetricValue."))
        self.write({'state': 'done', 'result': self._report_text(report)})
        return {
            'type': 'ir.actions.act_window',
            'name': _("Import Machine Standards"),
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def _read_sheets(self):
        try:
            return read_xlsx_sheets(base64.b64decode(self.file))
        except Exception as exc:
            raise UserError(_("This file cannot be read as an Excel workbook (.xlsx): %s", exc)) from exc

    def _lookup_context(self):
        machines = {}
        for workcenter in self.env['mrp.workcenter'].search([]):
            for key in (workcenter.name, workcenter.code):
                if key:
                    machines.setdefault(clean(key).lower(), workcenter)
        return {'machines': machines, 'cache': {}}

    def _named(self, context, model, name):
        key = (model, name.lower())
        cache = context['cache']
        if key not in cache:
            Model = self.env[model].with_context(active_test=False)
            record = Model.search([]).filtered(lambda item: clean(item.name).lower() == name.lower())[:1]
            cache[key] = record or Model.create({'name': name})
        return cache[key]

    def _machine(self, context, report, name):
        workcenter = context['machines'].get(name.lower())
        if not workcenter:
            report.unknown_machines.add(name)
        return workcenter

    def _import_profile_row(self, context, report, sheet, row_number, record):
        machine_name = meaningful(record.get('machine'))
        system_name = meaningful(record.get('system'))
        component_name = meaningful(record.get('component'))
        if not machine_name or not system_name or not component_name:
            report.skip(sheet, row_number, _("machine, system or component is empty"))
            return
        workcenter = self._machine(context, report, machine_name)
        if not workcenter:
            return
        system = self._named(context, 'mes.standard.system', system_name)
        position_name = meaningful(record.get('position'))
        position = self._named(context, 'mes.standard.position', position_name) if position_name \
            else self.env['mes.standard.position']
        component_type = self._named(context, 'mes.standard.component.type', component_name)
        if not component_type.system_id:
            component_type.system_id = system
        part_number = meaningful(record.get('part_number'))
        serial_number = meaningful(record.get('serial_number'))
        description = meaningful(record.get('description'))
        slot = self._slot(workcenter, system, position, component_type, part_number, description, report)
        values = {key: value for key, value in (('part_number', part_number), ('serial_number', serial_number),
                                                ('description', description)) if value}
        current = slot.current_component_id
        if current:
            changed = {key: value for key, value in values.items() if current[key] != value}
            if changed:
                current.write(changed)
                report.add('component_updated')
        else:
            self.env['mes.machine.component'].create(dict(values, slot_id=slot.id, date_installed=False))
            report.add('component_created')

    def _slot(self, workcenter, system, position, component_type, part_number, description, report):
        Slot = self.env['mes.standard.slot']
        slot = Slot.search([
            ('workcenter_id', '=', workcenter.id),
            ('system_id', '=', system.id),
            ('position_id', '=', position.id),
            ('component_type_id', '=', component_type.id),
        ], limit=1)
        standard = part_number if self.use_installed_as_standard else ''
        if not slot:
            report.add('slot_created')
            return Slot.create({
                'workcenter_id': workcenter.id,
                'system_id': system.id,
                'position_id': position.id,
                'component_type_id': component_type.id,
                'expected_part_number': standard or False,
                'description': description or False,
            })
        changes = {}
        if standard and normalize_part_number(standard) not in slot._standard_part_numbers():
            changes['expected_part_number'] = standard
        if description and slot.description != description:
            changes['description'] = description
        if changes:
            slot.write(changes)
            report.add('slot_updated')
        return slot

    def _import_metric_row(self, context, report, sheet, row_number, record):
        machine_name = meaningful(record.get('machine'))
        system_name = meaningful(record.get('system'))
        name = parameter_name(record.get('parameter'))
        if not machine_name or not system_name or not name:
            report.skip(sheet, row_number, _("machine, system or parameter is empty"))
            return
        workcenter = self._machine(context, report, machine_name)
        if not workcenter:
            return
        raw_value = record.get('value')
        number = as_number(raw_value)
        text = meaningful(raw_value)
        if number is None and not text:
            report.skip(sheet, row_number, _("%s has no value", name))
            return
        system = self._named(context, 'mes.standard.system', system_name)
        unit = meaningful(record.get('unit'))
        parameter = self._parameter(context, system, name, unit, number is not None)
        if parameter.value_type == 'number' and number is None:
            report.skip(sheet, row_number, _("%(parameter)s needs a number, not %(value)s", parameter=name,
                                             value=text))
            return
        position_name = meaningful(record.get('position'))
        position = self._named(context, 'mes.standard.position', position_name) if position_name \
            else self.env['mes.standard.position']
        values = {'value_number': number} if parameter.value_type == 'number' else {'value_text': text}
        Setting = self.env['mes.standard.setting']
        setting = Setting.search([
            ('workcenter_id', '=', workcenter.id),
            ('parameter_id', '=', parameter.id),
            ('position_id', '=', position.id),
            ('product_tmpl_id', '=', False),
            ('attribute_value_ids', '=', False),
        ], limit=1)
        if setting:
            changed = {key: value for key, value in values.items() if setting[key] != value}
            if changed:
                setting.write(changed)
                report.add('setting_updated')
            return
        Setting.create(dict(values, workcenter_id=workcenter.id, parameter_id=parameter.id,
                            position_id=position.id))
        report.add('setting_created')

    def _parameter(self, context, system, name, unit, numeric):
        key = ('mes.standard.parameter', system.id, name.lower())
        cache = context['cache']
        if key not in cache:
            Parameter = self.env['mes.standard.parameter'].with_context(active_test=False)
            parameter = Parameter.search([('system_id', '=', system.id)]).filtered(
                lambda item: clean(item.name).lower() == name.lower())[:1]
            if not parameter:
                parameter = Parameter.create({
                    'name': name,
                    'system_id': system.id,
                    'unit': unit,
                    'value_type': 'number' if numeric else 'text',
                })
            elif unit and not parameter.unit:
                parameter.unit = unit
            cache[key] = parameter
        return cache[key]

    def _report_text(self, report):
        labels = [
            ('slot_created', _("Positions added")),
            ('slot_updated', _("Positions updated")),
            ('component_created', _("Installed components added")),
            ('component_updated', _("Installed components updated")),
            ('setting_created', _("Settings added")),
            ('setting_updated', _("Settings updated")),
        ]
        lines = [f"{label}: {report.counts.get(key, 0)}" for key, label in labels]
        if report.unknown_machines:
            lines.append(_("Machines not found in Odoo: %s", ', '.join(sorted(report.unknown_machines))))
        if report.skipped:
            lines.append(_("Rows skipped:"))
            lines.extend(_("  %(sheet)s, row %(row)s: %(reason)s", sheet=sheet, row=number, reason=reason)
                         for sheet, number, reason in report.skipped)
        return '\n'.join(lines)
