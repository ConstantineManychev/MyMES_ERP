import logging
from datetime import timedelta

from odoo import models, fields, api, _
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)

LOOKBACK_DAYS = 30
STALE_MIN_SECONDS = 300
STALE_POLL_FACTOR = 10
TRUE_TEXTS = {'1', 'true', 'on', 'yes', 'y'}
DECIMALS = [('auto', 'Auto')] + [(str(digits), str(digits)) for digits in range(7)]


def process_kind(show_as, param_type, value_str):
    if show_as != 'auto':
        return show_as
    if param_type == 'bool':
        return 'bool'
    if param_type == 'string':
        return 'text'
    if param_type in ('int', 'double'):
        return 'number'
    return 'text' if value_str is not None else 'number'


def process_value(kind, value, value_str):
    if value is None and value_str is None:
        return None
    if kind == 'bool':
        if value is not None:
            return bool(value)
        return value_str.strip().lower() in TRUE_TEXTS
    if kind == 'number':
        if value is not None:
            return float(value)
        try:
            return float(value_str.strip().replace(',', '.'))
        except ValueError:
            return value_str
    if value_str is not None:
        return value_str
    return float(value)


def stale_after(poll_type, poll_frequency_ms):
    if poll_type != 'cyclic':
        return None
    return max(STALE_MIN_SECONDS, STALE_POLL_FACTOR * (poll_frequency_ms or 0) / 1000.0)


class MesBoardProcess(models.Model):
    _name = 'mes.board.process'
    _description = 'Process Shown On The Supervisor Dashboard'
    _order = 'machine_id, sequence, id'

    machine_id = fields.Many2one('mes.machine.settings', string='Machine', required=True, ondelete='cascade',
                                 index=True)
    sequence = fields.Integer(string='Sequence', default=10)
    signal_id = fields.Many2one('mes.signal.process', string='Process Signal', required=True, ondelete='cascade',
                                domain="[('machine_id', '=', machine_id)]")
    label = fields.Char(string='Short Name', required=True, size=24,
                        help="Shown in the tile header of the supervisor dashboard; keep it short, for example "
                             "Glue or Width.")
    show_as = fields.Selection([
        ('auto', 'From Data Type'),
        ('bool', 'On/Off'),
        ('number', 'Number'),
        ('text', 'Text'),
    ], string='Show As', required=True, default='auto',
        help="From Data Type follows the signal: Boolean is shown as a switch, Integer and Double as a number, "
             "String as text. With Auto the latest value decides between number and text, so pick On/Off "
             "for flags that are logged as 0 and 1.")
    decimals = fields.Selection(DECIMALS, string='Decimals', required=True, default='auto',
                                help="Auto keeps four significant digits, for example 0.01111, 50.13 or 201.")
    unit = fields.Char(string='Unit', size=12, help="Shown in the full list and the tooltip, not in the header.")
    active = fields.Boolean(string='Active', default=True)

    @api.onchange('signal_id')
    def _onchange_signal_id(self):
        if self.signal_id and not self.label:
            self.label = (self.signal_id.process_id.name or self.signal_id.tag_name or '')[:24]

    @api.constrains('signal_id', 'machine_id')
    def _check_signal_machine(self):
        for line in self:
            if line.signal_id.machine_id != line.machine_id:
                raise ValidationError(_("%(signal)s does not belong to %(machine)s.",
                                        signal=line.signal_id.display_name, machine=line.machine_id.name))

    @api.model
    def _board_values(self, machines):
        lines = self.sudo().search([
            ('machine_id', 'in', machines.machine_settings_id.ids),
            ('signal_id.active', '=', True),
        ])
        if not lines:
            return {}
        latest, failed = self._latest_values(lines)
        now_local = self.env['mes.count.dashboard']._now_local()
        result = {}
        for line in lines:
            row = latest.get((line.machine_id.name, line.signal_id.tag_name))
            result.setdefault(line.machine_id.id, []).append(line._board_entry(row, now_local, failed))
        return result

    @api.model
    def _latest_values(self, lines):
        keys = sorted({(line.machine_id.name, line.signal_id.tag_name) for line in lines})
        try:
            with self.env['mes.timescale.base']._connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT k.machine_name, k.tag_name, p.time, p.value, p.value_str
                        FROM unnest(%s::text[], %s::text[]) AS k(machine_name, tag_name)
                        LEFT JOIN LATERAL (
                            SELECT t.time, t.value, t.value_str
                            FROM telemetry_process t
                            WHERE t.machine_name = k.machine_name
                              AND t.tag_name = k.tag_name
                              AND t.time > NOW() - make_interval(days => %s)
                            ORDER BY t.time DESC
                            LIMIT 1
                        ) p ON TRUE
                    """, ([key[0] for key in keys], [key[1] for key in keys], LOOKBACK_DAYS))
                    rows = cur.fetchall()
        except UserError:
            _logger.warning("Supervisor dashboard: latest process values are not available")
            return {}, True
        return {(machine, tag): (moment, value, text) for machine, tag, moment, value, text in rows
                if moment is not None}, False

    def _board_entry(self, row, now_local, failed):
        self.ensure_one()
        signal = self.signal_id
        moment, value, text = row or (None, None, None)
        kind = process_kind(self.show_as, signal.param_type, text)
        entry = {
            'id': self.id,
            'label': self.label,
            'name': signal.process_id.complete_name or signal.tag_name,
            'kind': kind,
            'value': process_value(kind, value, text),
            'decimals': self.decimals,
            'unit': self.unit or '',
            'at': '',
            'stale': False,
            'missing': failed or moment is None,
        }
        if moment is not None:
            local = moment.replace(tzinfo=None)
            limit = stale_after(signal.poll_type, signal.poll_frequency)
            entry['at'] = local.strftime('%H:%M') if local.date() == now_local.date() \
                else local.strftime('%d/%m %H:%M')
            entry['stale'] = bool(limit) and now_local - local > timedelta(seconds=limit)
        return entry


class MesMachineSettings(models.Model):
    _inherit = 'mes.machine.settings'

    board_process_ids = fields.One2many('mes.board.process', 'machine_id', string='Dashboard Processes')
