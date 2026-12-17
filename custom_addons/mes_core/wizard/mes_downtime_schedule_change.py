from markupsafe import Markup

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError

from ..models.mes_downtime_pattern import (
    DAY_MINUTES, WEEK_MINUTES, block_lines, chain_bounds, line_inside_chain, weekly_pattern,
)
from ..models.mes_planned_downtime import LOOKBACK, NO_SYNC_KEY, WEEKDAY_SELECTION

NAME_MACHINES = 4


def hours_to_minutes(value):
    return int(round((value or 0.0) * 60))


class MesDowntimeScheduleChange(models.TransientModel):
    _name = 'mes.downtime.schedule.change'
    _description = 'Change Regular Planned Downtime From A Moment'

    at = fields.Datetime(string='Change From', required=True, default=lambda self: fields.Datetime.now().replace(
        second=0, microsecond=0))
    until = fields.Datetime(
        string='Back To Current Schedule At',
        help="Leave empty to keep the change. Set it, for example a month later, to return these machines to the "
             "schedule they have now.")
    machine_ids = fields.Many2many('mrp.workcenter', 'mes_dt_change_machine_rel', 'change_id', 'machine_id',
                                   string='Only Machines',
                                   help="Leave empty to see the regular downtime of every machine.")
    line_ids = fields.One2many('mes.downtime.schedule.change.line', 'change_id', string='Regular Downtime')
    preview_html = fields.Html(string='What Will Change', compute='_compute_preview_html', sanitize=False)

    def _calendar(self):
        return self.env['mes.downtime.calendar']

    def _rules(self):
        return self.env['mes.planned.downtime'].sudo().with_context(active_test=False)

    def _active_rules(self, at):
        return self._rules().search([
            ('rule_type', '=', 'weekly'),
            ('active', '=', True),
            '|', ('active_from', '=', False), ('active_from', '<=', at),
            '|', ('active_until', '=', False), ('active_until', '>', at),
        ], order='name, id')

    @api.onchange('at', 'machine_ids')
    def _onchange_snapshot(self):
        commands = [(5, 0, 0)]
        if self.at:
            wanted = set(self.machine_ids.ids)
            for rule in self._active_rules(self.at):
                machines = rule.machine_ids.filtered(lambda machine: not wanted or machine.id in wanted)
                if not machines:
                    continue
                for offset, length in rule._weekly_pattern():
                    bounds = chain_bounds(offset, length)
                    commands.append((0, 0, {
                        'rule_id': rule.id,
                        'chain_offset': offset,
                        'chain_length': length,
                        'machine_ids': [(6, 0, machines.ids)],
                        'action': 'keep',
                        'from_day': str(bounds['from_day']),
                        'from_time': bounds['from_minute'] / 60.0,
                        'to_day': str(bounds['to_day']),
                        'to_time': bounds['to_minute'] / 60.0,
                    }))
        self.line_ids = commands

    @api.depends('at', 'until', 'line_ids.action', 'line_ids.machine_ids', 'line_ids.from_day',
                 'line_ids.from_time', 'line_ids.to_day', 'line_ids.to_time')
    def _compute_preview_html(self):
        for change in self:
            try:
                plans = change._plans()
            except (UserError, ValidationError) as error:
                change.preview_html = Markup('<p class="text-danger">%s</p>') % error.args[0]
                continue
            change.preview_html = change._preview(plans)

    def _day_names(self):
        return dict(self.env['mes.downtime.schedule.change.line']._fields['from_day']._description_selection(
            self.env))

    def _pattern_label(self, lines):
        names = self._day_names()
        chains = []
        for offset, length in weekly_pattern(lines):
            bounds = chain_bounds(offset, length)
            chains.append("%s %02d:%02d → %s %02d:%02d" % (
                names[str(bounds['from_day'])], *divmod(bounds['from_minute'], 60),
                names[str(bounds['to_day'])], *divmod(bounds['to_minute'], 60)))
        return ', '.join(chains) or _("no downtime")

    def _plans(self):
        self.ensure_one()
        if self.until and self.at and self.until <= self.at:
            raise ValidationError(_("The return to the current schedule must be after the change."))
        plans = []
        for rule in self.line_ids.mapped('rule_id')._origin:
            rows = self.line_ids.filtered(lambda row: row.rule_id._origin == rule and row.action != 'keep')
            if not rows:
                continue
            original = self._calendar()._rule_lines(rule)
            original_pattern = weekly_pattern(original)
            groups = {}
            for machine in rule.machine_ids:
                own = rows.filtered(lambda row: machine.id in row.machine_ids._origin.ids)
                if not own:
                    continue
                lines = [line for line in original
                         if not any(line_inside_chain(line, row.chain_offset, row.chain_length) for row in own)]
                for row in own.filtered(lambda row: row.action == 'change'):
                    lines += row._new_lines()
                pattern = weekly_pattern(lines)
                if pattern == original_pattern:
                    continue
                group = groups.setdefault(tuple(pattern), {'lines': lines, 'machines': self.env['mrp.workcenter']})
                group['machines'] |= machine
            if groups:
                changed = self.env['mrp.workcenter'].union(*(group['machines'] for group in groups.values()))
                plans.append({
                    'rule': rule,
                    'original': original,
                    'groups': list(groups.values()),
                    'changed': changed,
                    'all': changed == rule.machine_ids,
                })
        return plans

    def _preview(self, plans):
        if not plans:
            return Markup('<p class="text-muted">%s</p>') % _(
                "Nothing changes yet: pick Change or Delete on the periods that should change.")
        items = []
        for plan in plans:
            rule = plan['rule']
            if plan['all']:
                closing = _("%s ends at the change.", rule.name)
            else:
                closing = _("%(machines)s leave %(rule)s; it stays for the other machines.",
                            machines=', '.join(plan['changed'].mapped('name')), rule=rule.name)
            groups = [Markup('<li>%s: %s</li>') % (', '.join(group['machines'].mapped('name')),
                                                   self._pattern_label(group['lines']))
                      for group in plan['groups']]
            back = Markup('<li>%s</li>') % _("Back to %s at the return date.", self._pattern_label(plan['original'])) \
                if self.until else ''
            items.append(Markup('<li><strong>%s</strong> %s<ul>%s%s</ul></li>') % (
                rule.name, closing, Markup('').join(groups), back))
        return Markup('<ul class="mb-0">%s</ul>') % Markup('').join(items)

    def _name_for(self, rule, machines):
        if machines == rule.machine_ids:
            return rule.name
        names = machines.mapped('name')
        label = ', '.join(names[:NAME_MACHINES]) + ('…' if len(names) > NAME_MACHINES else '')
        return f"{rule.name} ({label})"

    def _copy(self, rule, machines, lines, active_from, active_until, predecessor=None):
        return rule.with_context(**{NO_SYNC_KEY: True}).copy({
            'name': self._name_for(rule, machines),
            'machine_ids': [(6, 0, machines.ids)],
            'weekly_line_ids': self._calendar()._line_commands(lines)[1:],
            'active_from': active_from,
            'active_until': active_until or False,
            'predecessor_id': predecessor.id if predecessor else False,
            'active': True,
        }).with_context(**{NO_SYNC_KEY: False})

    def _apply_plan(self, plan, at, until, horizon):
        rule = plan['rule']
        changed = plan['changed']
        started = not rule.active_from or rule.active_from < at
        original_until = rule.active_until
        flat = self.env['mes.flat.downtime'].sudo()
        to_sync = []
        if plan['all']:
            if started:
                rule.with_context(**{NO_SYNC_KEY: True}).write({'active_until': at})
        else:
            if started:
                history = self._copy(rule, changed, plan['original'], rule.active_from, at)
                flat.search([('rule_id', '=', rule.id), ('machine_id', 'in', changed.ids),
                             ('start_time', '<', at)]).write({'rule_id': history.id})
                rule.exception_ids.filtered(lambda item: item.machine_id in changed and item.original_start < at) \
                    .write({'rule_id': history.id})
                to_sync.append((history, at - LOOKBACK))
            rule.with_context(**{NO_SYNC_KEY: True}).write(
                {'machine_ids': [(3, machine.id) for machine in changed]})
        ends = until if until and (not original_until or until < original_until) else original_until
        successors = {}
        for group in plan['groups']:
            if not weekly_pattern(group['lines']):
                continue
            successor = self._copy(rule, group['machines'], group['lines'], at, ends, rule)
            to_sync.append((successor, at))
            for machine in group['machines']:
                successors[machine.id] = successor
        if until and ends == until:
            back = self._copy(rule, changed, plan['original'], until, original_until, rule)
            to_sync.append((back, until))
        later = rule.exception_ids.filtered(lambda item: item.machine_id in changed and item.original_start >= at)
        for exception in later:
            successor = successors.get(exception.machine_id.id)
            if successor:
                exception.rule_id = successor
            else:
                exception.unlink()
        if plan['all'] and not started:
            rule.write({'active': False})
        else:
            rule._sync_slots(definition=False, from_utc=at - LOOKBACK, until_utc=horizon)
        for record, start in to_sync:
            if start < horizon:
                record._sync_slots(from_utc=start, until_utc=horizon)

    def action_apply(self):
        self.ensure_one()
        self._calendar()._check_manager()
        plans = self._plans()
        if not plans:
            raise UserError(_("Nothing to change: pick Change or Delete on the periods that should change."))
        at = self.at.replace(second=0, microsecond=0)
        until = self.until.replace(second=0, microsecond=0) if self.until else False
        horizon = self._rules()._slot_horizon_utc()
        for plan in plans:
            self._apply_plan(plan, at, until, horizon)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'type': 'success',
                'message': _("Regular downtime changed for %s.", ', '.join(
                    self.env['mrp.workcenter'].union(*(plan['changed'] for plan in plans)).mapped('name'))),
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }


class MesDowntimeScheduleChangeLine(models.TransientModel):
    _name = 'mes.downtime.schedule.change.line'
    _description = 'Regular Planned Downtime Period To Change'
    _order = 'rule_id, chain_offset'

    change_id = fields.Many2one('mes.downtime.schedule.change', required=True, ondelete='cascade')
    rule_id = fields.Many2one('mes.planned.downtime', string='Schedule', required=True, readonly=True,
                              ondelete='cascade')
    rule_machine_ids = fields.Many2many(related='rule_id.machine_ids', string='Machines In Schedule')
    machine_ids = fields.Many2many('mrp.workcenter', 'mes_dt_change_line_machine_rel', 'line_id', 'machine_id',
                                   string='For Machines',
                                   help="The change applies only to these machines of the schedule.")
    chain_offset = fields.Integer(readonly=True)
    chain_length = fields.Integer(readonly=True)
    current_label = fields.Char(string='Now', compute='_compute_current_label')
    action = fields.Selection([
        ('keep', 'Keep'),
        ('change', 'Change'),
        ('delete', 'Delete'),
    ], string='Action', required=True, default='keep')
    from_day = fields.Selection(WEEKDAY_SELECTION, string='From Day', required=True, default='5')
    from_time = fields.Float(string='From', default=0.0)
    to_day = fields.Selection(WEEKDAY_SELECTION, string='To Day', required=True, default='0')
    to_time = fields.Float(string='To', default=0.0)

    @api.depends('chain_offset', 'chain_length')
    def _compute_current_label(self):
        names = dict(self._fields['from_day']._description_selection(self.env))
        for row in self:
            bounds = chain_bounds(row.chain_offset, row.chain_length)
            row.current_label = "%s %02d:%02d → %s %02d:%02d" % (
                names[str(bounds['from_day'])], *divmod(bounds['from_minute'], 60),
                names[str(bounds['to_day'])], *divmod(bounds['to_minute'], 60))

    def _new_lines(self):
        self.ensure_one()
        start = int(self.from_day) * DAY_MINUTES + hours_to_minutes(self.from_time)
        end = int(self.to_day) * DAY_MINUTES + hours_to_minutes(self.to_time)
        minutes = (hours_to_minutes(self.from_time), hours_to_minutes(self.to_time))
        if not all(0 <= value <= DAY_MINUTES for value in minutes):
            raise ValidationError(_("%s: times must be between 00:00 and 24:00.", self.rule_id.name))
        if start % WEEK_MINUTES == end % WEEK_MINUTES:
            raise ValidationError(_("%s: the new period must end after it starts.", self.rule_id.name))
        return block_lines(int(self.from_day), hours_to_minutes(self.from_time), int(self.to_day),
                           hours_to_minutes(self.to_time))
