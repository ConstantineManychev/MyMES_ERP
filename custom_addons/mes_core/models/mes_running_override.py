import logging
from datetime import datetime

from odoo import models, fields, api, _
from odoo.exceptions import ValidationError

from .mes_machine_performance import OVERRIDE_TAG

_logger = logging.getLogger(__name__)

OPERATORS = [
    ('eq', '='),
    ('ne', '≠'),
    ('bits', 'Has Bits'),
    ('gt', '>'),
    ('lt', '<'),
]


def matches(operator, actual, expected):
    if actual is None:
        return False
    if operator == 'eq':
        return actual == expected
    if operator == 'ne':
        return actual != expected
    if operator == 'bits':
        mask = int(expected)
        return mask != 0 and (int(actual) & mask) == mask
    if operator == 'gt':
        return actual > expected
    if operator == 'lt':
        return actual < expected
    return False


class MesRunningOverride(models.Model):
    _name = 'mes.running.override'
    _description = 'Stop While Running'
    _order = 'machine_id, sequence, id'

    machine_id = fields.Many2one('mes.machine.settings', string='Machine', required=True, ondelete='cascade',
                                 index=True)
    sequence = fields.Integer(default=10)
    event_id = fields.Many2one(
        'mes.event', string='Reported As', required=True,
        help="The stop reason written to the alarms while the conditions hold and the machine state is running. "
             "That time is cut out of running and counts as downtime in every report.")
    condition_ids = fields.One2many('mes.running.override.condition', 'override_id', string='Conditions',
                                    copy=True)
    conditions_text = fields.Char(string='When', compute='_compute_conditions_text')
    active = fields.Boolean(default=True)

    @api.depends('condition_ids.tag_name', 'condition_ids.operator', 'condition_ids.value')
    def _compute_conditions_text(self):
        labels = dict(OPERATORS)
        for rule in self:
            rule.conditions_text = ' + '.join(
                '%s %s %s' % (condition.tag_name, labels.get(condition.operator, ''), condition.value)
                for condition in rule.condition_ids)

    @api.depends('event_id', 'conditions_text')
    def _compute_display_name(self):
        for rule in self:
            rule.display_name = '%s: %s' % (rule.event_id.name or '', rule.conditions_text or '')

    @api.constrains('condition_ids')
    def _check_conditions(self):
        for rule in self:
            if not rule.condition_ids:
                raise ValidationError(_("Stop while running %s needs at least one condition.",
                                        rule.event_id.name or ''))

    def _ordered(self):
        return self.filtered('active').sorted(lambda rule: (-len(rule.condition_ids), rule.sequence, rule.id))

    def _active_rule(self, values):
        for rule in self:
            if all(matches(condition.operator, values.get(condition.tag_name), condition.value)
                   for condition in rule.condition_ids):
                return rule
        return self.browse()


class MesRunningOverrideCondition(models.Model):
    _name = 'mes.running.override.condition'
    _description = 'Stop While Running Condition'
    _order = 'override_id, id'

    override_id = fields.Many2one('mes.running.override', string='Stop While Running', required=True,
                                  ondelete='cascade', index=True)
    tag_name = fields.Char(string='Signal Tag', required=True)
    operator = fields.Selection(OPERATORS, string='Check', required=True, default='eq')
    value = fields.Float(string='Value', required=True, default=1.0, digits=(16, 0))
    poll_frequency = fields.Integer(string='Freq (ms)', default=1000)

    @api.constrains('operator', 'value')
    def _check_bits(self):
        for condition in self:
            if condition.operator == 'bits' and (condition.value <= 0 or condition.value != int(condition.value)):
                raise ValidationError(_("Has Bits needs a positive whole number, for example 16384."))


class MesMachineSettings(models.Model):
    _inherit = 'mes.machine.settings'

    running_override_ids = fields.One2many('mes.running.override', 'machine_id', string='Stops While Running',
                                           context={'active_test': False})

    def _override_tag_polls(self):
        self.ensure_one()
        polls = {}
        for condition in self.running_override_ids.filtered('active').condition_ids:
            frequency = condition.poll_frequency or 1000
            polls[condition.tag_name] = min(polls.get(condition.tag_name, frequency), frequency)
        return sorted(polls.items())

    def _override_tags(self):
        self.ensure_one()
        return sorted(set(self.running_override_ids.filtered('active').mapped('condition_ids.tag_name')))

    def _override_points(self, tags, start_moment, end_moment):
        self.ensure_one()
        query = """
            SELECT time, tag_name, value, 1 AS initial FROM (
                SELECT DISTINCT ON (tag_name) time, tag_name, value
                  FROM {table}
                 WHERE machine_name = %(machine)s AND tag_name = ANY(%(tags)s) AND time <= %(start)s
                 ORDER BY tag_name, time DESC
            ) first_values
            UNION ALL
            SELECT time, tag_name, value, 0 AS initial
              FROM {table}
             WHERE machine_name = %(machine)s AND tag_name = ANY(%(tags)s) AND time > %(start)s
               {end_filter}
        """
        params = {'machine': self.name, 'tags': list(tags), 'start': start_moment, 'end': end_moment}
        end_filter = 'AND time <= %(end)s' if end_moment else ''
        initial, changes = {}, []
        with self.env['mes.timescale.base']._connection() as connection:
            for table in ('telemetry_event', 'telemetry_process'):
                try:
                    with connection.cursor() as cursor:
                        cursor.execute(query.format(table=table, end_filter=end_filter), params)
                        rows = cursor.fetchall()
                except Exception as error:
                    connection.rollback()
                    _logger.warning("Stops while running: %s could not be read for %s: %s", table, self.name, error)
                    continue
                for moment, tag, value, first in rows:
                    if value is None:
                        continue
                    if first:
                        initial[tag] = float(value)
                    else:
                        changes.append((naive(moment), tag, float(value)))
        changes.sort(key=lambda point: point[0])
        return initial, changes

    def _apply_running_overrides(self, workcenter, rows, classify):
        self.ensure_one()
        rules = self.running_override_ids._ordered()
        if not rules or not rows:
            return rows
        tags = self._override_tags()
        known_ends = [naive(row[1]) for row in rows if row[1]]
        start = naive(rows[0][0])
        end = max(known_ends + [naive(row[0]) for row in rows]) if rows[-1][1] else None
        values, changes = self._override_points(tags, start, end)
        result = []
        index = 0
        for row in rows:
            row_start, row_end = naive(row[0]), naive(row[1]) if row[1] else None
            while index < len(changes) and changes[index][0] <= row_start:
                values[changes[index][1]] = changes[index][2]
                index += 1
            if classify(row[2], row[3]) != 'mes.performance.running':
                result.append(row)
                continue
            pieces = []
            piece_start, current = row[0], rules._active_rule(values)
            while index < len(changes) and (row_end is None or changes[index][0] < row_end):
                moment = changes[index][0]
                while index < len(changes) and changes[index][0] == moment:
                    values[changes[index][1]] = changes[index][2]
                    index += 1
                rule = rules._active_rule(values)
                if rule != current:
                    pieces.append((piece_start, moment, current))
                    piece_start, current = moment, rule
            pieces.append((piece_start, row[1], current))
            for piece_start, piece_end, rule in pieces:
                if rule:
                    result.append((piece_start, piece_end, OVERRIDE_TAG, rule.id) + tuple([0] * (len(row) - 4)))
                else:
                    result.append((piece_start, piece_end) + tuple(row[2:]))
        return result


def naive(moment):
    if moment is None:
        return None
    if isinstance(moment, str):
        cleaned = moment.replace('T', ' ').replace('Z', '')
        try:
            return datetime.strptime(cleaned[:26], '%Y-%m-%d %H:%M:%S.%f')
        except ValueError:
            return fields.Datetime.to_datetime(cleaned[:19])
    return moment.replace(tzinfo=None) if getattr(moment, 'tzinfo', None) else moment
