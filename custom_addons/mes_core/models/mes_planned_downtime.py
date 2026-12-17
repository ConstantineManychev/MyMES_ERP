from odoo import models, fields, api, _
from datetime import datetime, timedelta, time
import pytz

import logging

from odoo.exceptions import UserError, ValidationError

from .mes_downtime_pattern import weekly_pattern, weekly_occurrences, interval_difference

_logger = logging.getLogger(__name__)

WEEKDAY_SELECTION = [
    ('0', 'Monday'),
    ('1', 'Tuesday'),
    ('2', 'Wednesday'),
    ('3', 'Thursday'),
    ('4', 'Friday'),
    ('5', 'Saturday'),
    ('6', 'Sunday'),
]

DAY_END_OF_DAY = 24.0
PM_OPEN_DAYS = 30
PM_EXTEND_BEFORE_DAYS = 7
PM_ORIGINS = ('kiosk', 'workcenter', 'dashboard')
PM_SYNC_KEY = 'mes_pm_times_synced'
MANAGER_GROUP = 'mes_core.group_mes_manager'
SLOT_HORIZON_DAYS = 14
LOOKBACK = timedelta(days=8)
NO_SYNC_KEY = 'mes_downtime_no_sync'
HISTORY_KEY = 'mes_downtime_history_edit'
DEFINITION_FIELDS = {'weekly_line_ids', 'machine_ids', 'active_from', 'rule_type', 'date_start', 'date_end'}
BOUND_FIELDS = {'active_until', 'active'}


class MesPlannedDowntime(models.Model):
    _name = 'mes.planned.downtime'
    _description = 'Planned Downtime Rule'

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)

    rule_type = fields.Selection([
        ('one_time', 'One Time'),
        ('weekly', 'Weekly Schedule'),
    ], default='weekly', required=True)

    machine_ids = fields.Many2many('mrp.workcenter', string='Affected Machines')
    event_id = fields.Many2one('mes.event', string='Downtime Event')
    origin = fields.Selection([
        ('manual', 'Manual'),
        ('kiosk', 'Kiosk'),
        ('workcenter', 'Work Center List'),
        ('dashboard', 'Supervisor Dashboard'),
    ], default='manual', required=True)
    open_ended = fields.Boolean(
        string='Until Stopped', readonly=True,
        help="Started from the work center list or the supervisor dashboard: it lasts until someone "
             "stops it or an operator logs in on the machine.")
    started_by = fields.Char(string='Started By', readonly=True)
    started_at = fields.Datetime(
        string='Started At',
        help="Start of this PM. Changing it moves the start of the downtime.")
    finished_by = fields.Char(string='Stopped By', readonly=True)
    finished_at = fields.Datetime(
        string='Stopped At',
        help="End of this PM. Set it to end the downtime at that moment; clear it to let the PM run "
             "until someone stops it.")
    pm_runs_until = fields.Datetime(related='date_end', string='Runs Until', readonly=True)
    closed_early = fields.Boolean(
        string='Closed Before Shift End', default=False,
        help="Set when a technician finished the kiosk downtime manually, so that it "
             "is not continued into the next shift.")

    date_start = fields.Datetime(string='Start')
    date_end = fields.Datetime(string='End')

    active_from = fields.Datetime(
        string='Active From',
        help="The schedule starts working at this moment. Empty means it has always worked.")
    active_until = fields.Datetime(
        string='Active Until',
        help="The schedule stops working at this moment. Empty means it has no end.")
    predecessor_id = fields.Many2one('mes.planned.downtime', string='Replaces', readonly=True,
                                     ondelete='set null',
                                     help="The schedule this one continues after a change.")

    weekly_line_ids = fields.One2many(
        'mes.planned.downtime.line', 'rule_id', string='Weekly Intervals')
    exception_ids = fields.One2many('mes.planned.downtime.exception', 'rule_id',
                                    string='Changed Occurrences')
    slot_count = fields.Integer(compute='_compute_slot_count', string='Occurrences')

    def _compute_slot_count(self):
        groups = self.env['mes.flat.downtime'].sudo().read_group(
            [('rule_id', 'in', self.ids)], ['rule_id'], ['rule_id'])
        counts = {group['rule_id'][0]: group['rule_id_count'] for group in groups}
        for rule in self:
            rule.slot_count = counts.get(rule.id, 0)

    def action_open_slots(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _("Occurrences: %s", self.name),
            'res_model': 'mes.flat.downtime',
            'view_mode': 'tree',
            'search_view_id': [self.env.ref('mes_core.view_mes_flat_downtime_search').id],
            'domain': [('rule_id', '=', self.id)],
            'context': {'create': False},
        }

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('event_id'):
                vals['event_id'] = self._default_downtime_event_id()
        rules = super().create(vals_list)
        if not self.env.context.get(NO_SYNC_KEY):
            rules.filtered(lambda rule: rule.origin == 'manual')._sync_slots()
        return rules

    def write(self, vals):
        pm_times = not self.env.context.get(PM_SYNC_KEY) and bool({'started_at', 'finished_at'} & set(vals))
        stopped_before = {rule.id: bool(rule.finished_at) for rule in self} if pm_times else {}
        bounds_before = {rule.id: rule.active_until for rule in self}
        if 'active' in vals and 'active_until' not in vals:
            self._bound_on_archive(bool(vals['active']))
        result = super().write(vals)
        if pm_times:
            pm_rules = self.filtered(lambda rule: rule.origin in PM_ORIGINS and rule.rule_type == 'one_time')
            pm_rules.with_context(**{PM_SYNC_KEY: True})._apply_pm_times(stopped_before)
        if self.env.context.get(NO_SYNC_KEY) or self.env.context.get(PM_SYNC_KEY):
            return result
        changed = set(vals)
        if changed & DEFINITION_FIELDS or vals.get('active'):
            self._sync_slots()
        elif changed & BOUND_FIELDS:
            now = fields.Datetime.now()
            for rule in self:
                moments = [moment for moment in (bounds_before.get(rule.id), rule.active_until) if moment]
                rule._sync_slots(definition=False, from_utc=min(moments + [now]) - LOOKBACK)
        return result

    def _bound_on_archive(self, activating):
        now = fields.Datetime.now().replace(microsecond=0)
        weekly = self.filtered(lambda rule: rule.rule_type == 'weekly' and rule.active != activating)
        if activating:
            stopped = weekly.filtered(lambda rule: rule.active_until and rule.active_until <= now)
            stopped.with_context(**{NO_SYNC_KEY: True}).write({'active_until': False})
        else:
            running = weekly.filtered(lambda rule: (not rule.active_until or rule.active_until > now)
                                      and (not rule.active_from or rule.active_from < now))
            running.with_context(**{NO_SYNC_KEY: True}).write({'active_until': now})

    def unlink(self):
        Flat = self.env['mes.flat.downtime'].sudo()
        if not self.env.context.get(HISTORY_KEY) and Flat.search_count([
                ('rule_id', 'in', self.ids), ('start_time', '<', fields.Datetime.now())]):
            raise UserError(_("This planned downtime already has occurrences in the past. Archive it instead, "
                              "or delete single occurrences in the planned downtime calendar."))
        Flat.search([('rule_id', 'in', self.ids)]).unlink()
        return super().unlink()

    @api.model
    def _schedule_tz(self):
        return pytz.timezone(self.env.company.tz or self.env.context.get('tz') or self.env.user.tz or 'UTC')

    @api.model
    def _to_utc(self, local_moment):
        return self._schedule_tz().localize(local_moment, is_dst=False).astimezone(pytz.utc).replace(tzinfo=None)

    @api.model
    def _to_local(self, moment_utc):
        return pytz.utc.localize(moment_utc).astimezone(self._schedule_tz()).replace(tzinfo=None)

    @api.model
    def _slot_horizon_utc(self, days_ahead=SLOT_HORIZON_DAYS):
        today = self._to_local(fields.Datetime.now()).date()
        return self._to_utc(datetime.combine(today + timedelta(days=days_ahead + 1), time(0, 0)))

    def _weekly_pattern(self):
        self.ensure_one()
        return weekly_pattern([(line.weekday, line.hour_from, line.hour_to) for line in self.weekly_line_ids])

    def _effective_until(self):
        self.ensure_one()
        if self.active:
            return self.active_until or None
        if not self.active_until:
            return False
        return min(self.active_until, fields.Datetime.now())

    def _weekly_occurrences(self, start_utc, end_utc):
        self.ensure_one()
        pattern = self._weekly_pattern()
        until = self._effective_until()
        if not pattern or until is False:
            return []
        occurrences = []
        for local_start, local_end, _offset in weekly_occurrences(
                pattern, self._to_local(start_utc).date(), self._to_local(end_utc).date()):
            occurrence_start, occurrence_end = self._to_utc(local_start), self._to_utc(local_end)
            if self.active_from:
                occurrence_start = max(occurrence_start, self.active_from)
            if until:
                occurrence_end = min(occurrence_end, until)
            if occurrence_start < occurrence_end and start_utc <= occurrence_start < end_utc:
                occurrences.append((occurrence_start, occurrence_end))
        return occurrences

    def _weekly_wanted(self, start_utc, end_utc):
        self.ensure_one()
        exceptions = {(exception.machine_id.id, exception.original_start): exception
                      for exception in self.exception_ids}
        wanted = []
        for occurrence_start, occurrence_end in self._weekly_occurrences(start_utc, end_utc):
            for machine in self.machine_ids:
                exception = exceptions.get((machine.id, occurrence_start))
                if exception and exception.action == 'cancel':
                    continue
                moved = exception and exception.action == 'move'
                wanted.append({
                    'machine_id': machine.id,
                    'rule_id': self.id,
                    'start_time': exception.new_start if moved else occurrence_start,
                    'end_time': exception.new_end if moved else occurrence_end,
                    'occurrence_start': occurrence_start,
                })
        return wanted

    @api.model
    def _clipped_at(self, slots, moment):
        return [{
            'machine_id': slot.machine_id.id,
            'rule_id': slot.rule_id.id,
            'start_time': slot.start_time,
            'end_time': min(slot.end_time, moment),
            'occurrence_start': slot.occurrence_start or slot.start_time,
        } for slot in slots if slot.start_time < moment]

    @api.model
    def _apply_slot_diff(self, existing, wanted):
        wanted = [item for item in wanted if item['end_time'] > item['start_time']]
        exact = {}
        for slot in existing:
            exact.setdefault((slot.machine_id.id, slot.start_time, slot.end_time,
                              slot.occurrence_start or slot.start_time), []).append(slot)
        kept = set()
        unmatched = []
        for item in wanted:
            candidates = exact.get((item['machine_id'], item['start_time'], item['end_time'], item['occurrence_start']))
            if candidates:
                kept.add(candidates.pop().id)
            else:
                unmatched.append(item)
        spare = {}
        for slot in existing.filtered(lambda slot: slot.id not in kept):
            spare.setdefault((slot.machine_id.id, slot.occurrence_start or slot.start_time), []).append(slot)
        to_create = []
        for item in unmatched:
            candidates = spare.get((item['machine_id'], item['occurrence_start']))
            if not candidates:
                to_create.append(item)
                continue
            slot = candidates.pop()
            kept.add(slot.id)
            slot.write({'start_time': item['start_time'], 'end_time': item['end_time'],
                        'occurrence_start': item['occurrence_start'], 'rule_id': item['rule_id']})
        existing.filtered(lambda slot: slot.id not in kept).unlink()
        if to_create:
            self.env['mes.flat.downtime'].sudo().create(to_create)

    def _weekly_existing(self, start_utc, end_utc):
        self.ensure_one()
        return self.env['mes.flat.downtime'].sudo().search([
            ('rule_id', '=', self.id),
            '|',
            '&', ('occurrence_start', '>=', start_utc), ('occurrence_start', '<', end_utc),
            '&', '&', ('occurrence_start', '=', False), ('start_time', '>=', start_utc), ('start_time', '<', end_utc),
        ])

    def _sync_slots(self, definition=True, from_utc=None, until_utc=None):
        now = fields.Datetime.now().replace(microsecond=0)
        Flat = self.env['mes.flat.downtime'].sudo()
        for rule in self:
            if rule.rule_type == 'one_time':
                existing = Flat.search([('rule_id', '=', rule.id)])
                wanted = rule._one_time_wanted() if rule.active else self._clipped_at(existing, now)
            else:
                start = from_utc or (now if definition else now - LOOKBACK)
                end = until_utc or self._slot_horizon_utc()
                existing = rule._weekly_existing(start, end)
                wanted = rule._weekly_wanted(start, end)
            self._apply_slot_diff(existing, wanted)

    def _apply_pm_times(self, stopped_before):
        now_utc = fields.Datetime.now().replace(microsecond=0)
        for rule in self:
            start = rule.started_at or rule.date_start
            values = {'started_at': start, 'date_start': start}
            if rule.finished_at:
                if rule.finished_at <= start:
                    raise ValidationError(_("PM '%s' must stop after it starts.", rule.name))
                values.update({
                    'date_end': rule.finished_at,
                    'open_ended': False,
                    'closed_early': True,
                    'finished_by': rule.finished_by or self.env.user.name,
                })
            elif stopped_before.get(rule.id):
                values.update({
                    'date_end': max(now_utc, start) + timedelta(days=PM_OPEN_DAYS),
                    'open_ended': True,
                    'closed_early': False,
                    'finished_by': False,
                })
            rule.write(values)
            rule._sync_slots()

    @api.model
    def _default_downtime_event_id(self):
        return self.env.company.mes_planned_downtime_event_id.id or False

    def action_apply_default_event(self):
        default_event = self._default_downtime_event_id()
        if not default_event:
            return False
        self.filtered(lambda r: not r.event_id).write({'event_id': default_event})
        return True

    @api.constrains('rule_type', 'date_start', 'date_end', 'weekly_line_ids', 'active_from', 'active_until')
    def _check_rule_definition(self):
        for rule in self:
            if rule.rule_type == 'one_time':
                if not rule.date_start or not rule.date_end:
                    raise ValidationError("A one time rule needs both a start and an end.")
                if rule.date_end <= rule.date_start:
                    raise ValidationError("The end must be later than the start.")
            elif not rule.weekly_line_ids:
                raise ValidationError("A weekly rule needs at least one interval.")
            if rule.active_from and rule.active_until and rule.active_until <= rule.active_from:
                raise ValidationError(_("'%s' must stop working after it starts.", rule.name))

    @api.model
    def generate_flat_schedule_for_week(self, days_ahead=SLOT_HORIZON_DAYS):
        if isinstance(days_ahead, (list, tuple)) or not isinstance(days_ahead, int):
            days_ahead = SLOT_HORIZON_DAYS
        now = fields.Datetime.now().replace(microsecond=0)
        horizon = self._slot_horizon_utc(days_ahead)
        rules = self if self else self.search([
            ('rule_type', '=', 'weekly'),
            '|', ('active_until', '=', False), ('active_until', '>', now),
        ])
        for rule in rules:
            if rule.rule_type == 'one_time':
                rule._sync_slots()
            else:
                rule._sync_slots(from_utc=now, until_utc=horizon)

    @api.model
    def _active_pm_slots(self, workcenter):
        now_utc = fields.Datetime.now()
        return self.env['mes.flat.downtime'].sudo().search([
            ('machine_id', '=', workcenter.id),
            ('rule_id.rule_type', '=', 'one_time'),
            ('start_time', '<=', now_utc),
            ('end_time', '>', now_utc),
        ], order='start_time desc')

    @api.model
    def _finish_now(self, slots, who):
        now_utc = fields.Datetime.now()
        pm_slots = slots.filtered(lambda item: item.rule_id.rule_type == 'one_time')
        for slot in pm_slots:
            end = max(now_utc, slot.start_time + timedelta(seconds=1))
            rule = slot.rule_id.sudo()
            if len(rule.machine_ids) > 1:
                rule = self._detach_machine(slot)
            slot.write({'end_time': end})
            rule.with_context(**{PM_SYNC_KEY: True}).write({
                'date_end': end,
                'closed_early': True,
                'open_ended': False,
                'finished_by': who or False,
                'finished_at': now_utc,
            })
        return bool(pm_slots)

    @api.model
    def _detach_machine(self, slot):
        shared = slot.rule_id.sudo().with_context(**{NO_SYNC_KEY: True})
        own = shared.copy({
            'name': f"{shared.name} ({slot.machine_id.name})",
            'machine_ids': [(6, 0, [slot.machine_id.id])],
        })
        shared.write({'machine_ids': [(3, slot.machine_id.id)]})
        slot.write({'rule_id': own.id})
        return own.with_context(**{NO_SYNC_KEY: False})

    @api.model
    def start_workcenter_pm(self, workcenter, user, origin='workcenter'):
        active = self._active_pm_slots(workcenter)
        if active:
            return active[:1]
        now_utc = fields.Datetime.now().replace(microsecond=0)
        end_utc = now_utc + timedelta(days=PM_OPEN_DAYS)
        company = workcenter.company_id or self.env.company
        rule = self.sudo().create({
            'name': f"PM {workcenter.name} {self._format_local(workcenter, now_utc)} ({user.name})",
            'rule_type': 'one_time',
            'origin': origin,
            'open_ended': True,
            'event_id': company.mes_planned_downtime_event_id.id or False,
            'machine_ids': [(6, 0, [workcenter.id])],
            'date_start': now_utc,
            'date_end': end_utc,
            'started_by': user.name,
            'started_at': now_utc,
        })
        return self.env['mes.flat.downtime'].sudo().create({
            'machine_id': workcenter.id,
            'rule_id': rule.id,
            'start_time': now_utc,
            'end_time': end_utc,
        })

    @api.model
    def get_active_kiosk_downtime(self, workcenter):
        now_utc = fields.Datetime.now()
        return self.env['mes.flat.downtime'].sudo().search([
            ('machine_id', '=', workcenter.id),
            ('rule_id.origin', '=', 'kiosk'),
            ('start_time', '<=', now_utc),
            ('end_time', '>', now_utc),
        ], order='start_time desc', limit=1)

    @api.model
    def start_kiosk_downtime(self, workcenter, employee=False):
        active = self._active_pm_slots(workcenter)[:1]
        if active:
            return active

        now_utc = fields.Datetime.now()
        shift_end_utc = self._current_shift_end_utc(workcenter)
        if not shift_end_utc or shift_end_utc <= now_utc:
            raise UserError("The current shift is already over, cannot plan a downtime.")

        reopened = self._reopen_shift_downtime(workcenter, shift_end_utc)
        if reopened:
            return reopened

        author = employee.name if employee else self.env.user.name
        local_label = self._format_local(workcenter, now_utc)
        rule = self.sudo().create({
            'name': f"Kiosk downtime {workcenter.name} {local_label} ({author})",
            'rule_type': 'one_time',
            'origin': 'kiosk',
            'machine_ids': [(6, 0, [workcenter.id])],
            'date_start': now_utc,
            'date_end': shift_end_utc,
            'started_by': author,
            'started_at': now_utc,
        })
        return self.env['mes.flat.downtime'].sudo().create({
            'machine_id': workcenter.id,
            'rule_id': rule.id,
            'start_time': now_utc,
            'end_time': shift_end_utc,
        })

    @api.model
    def _reopen_shift_downtime(self, workcenter, shift_end_utc):
        shift_start_utc = self._current_shift_start_utc(workcenter)
        if not shift_start_utc:
            return False
        existing = self.env['mes.flat.downtime'].sudo().search([
            ('machine_id', '=', workcenter.id),
            ('rule_id.origin', '=', 'kiosk'),
            ('start_time', '>=', shift_start_utc),
            ('start_time', '<', shift_end_utc),
        ], order='start_time asc', limit=1)
        if not existing:
            return False
        existing.write({'end_time': shift_end_utc})
        existing.rule_id.sudo().with_context(**{PM_SYNC_KEY: True}).write({
            'date_end': shift_end_utc, 'closed_early': False, 'finished_by': False, 'finished_at': False})
        _logger.info("Kiosk downtime %s extended to the end of the shift for %s",
                     existing.id, workcenter.name)
        return existing

    @api.model
    def finish_on_operator_login(self, workcenter, who=False):
        return self._finish_now(self._active_pm_slots(workcenter), who)

    @api.model
    def _short_local(self, workcenter, moment_utc):
        if not moment_utc:
            return ''
        mac_tz = pytz.timezone(workcenter.company_id.tz or self.env.user.tz or 'UTC')
        local = pytz.utc.localize(moment_utc).astimezone(mac_tz)
        today = pytz.utc.localize(fields.Datetime.now()).astimezone(mac_tz).date()
        return local.strftime('%H:%M') if local.date() == today else local.strftime('%d/%m %H:%M')

    @api.model
    def _format_local(self, workcenter, moment_utc):
        mac_tz = pytz.timezone(workcenter.company_id.tz or self.env.user.tz or 'UTC')
        local = pytz.utc.localize(moment_utc).astimezone(mac_tz)
        return local.strftime('%Y-%m-%d %H:%M')

    @api.model
    def _current_shift_end_utc(self, workcenter):
        return self._current_shift_bound_utc(workcenter, 'end')

    @api.model
    def _current_shift_start_utc(self, workcenter):
        return self._current_shift_bound_utc(workcenter, 'start')

    @api.model
    def _current_shift_bound_utc(self, workcenter, bound):
        Shift = self.env['mes.shift'].sudo()
        s_loc, e_loc = Shift.get_current_shift_window(workcenter)
        target = s_loc if bound == 'start' else e_loc
        if not target:
            return None
        mac_tz = pytz.timezone(workcenter.company_id.tz or 'UTC')
        return mac_tz.localize(target, is_dst=False).astimezone(pytz.utc).replace(tzinfo=None)

    @api.model
    def extend_open_ended_pm(self):
        now_utc = fields.Datetime.now().replace(microsecond=0)
        rules = self.sudo().search([
            ('open_ended', '=', True),
            ('rule_type', '=', 'one_time'),
            ('date_end', '>', now_utc),
            ('date_end', '<', now_utc + timedelta(days=PM_EXTEND_BEFORE_DAYS)),
        ])
        new_end = now_utc + timedelta(days=PM_OPEN_DAYS)
        Flat = self.env['mes.flat.downtime'].sudo()
        for rule in rules:
            Flat.search([('rule_id', '=', rule.id), ('end_time', '>', now_utc)]).write({'end_time': new_end})
            rule.write({'date_end': new_end})
        return len(rules)

    @api.model
    def roll_over_kiosk_downtime(self):
        self.extend_open_ended_pm()
        Flat = self.env['mes.flat.downtime'].sudo()
        now_utc = fields.Datetime.now()
        Session = self.env['mes.kiosk.session'].sudo()

        expired = Flat.search([
            ('rule_id.origin', '=', 'kiosk'),
            ('end_time', '<=', now_utc),
            ('end_time', '>', fields.Datetime.subtract(now_utc, minutes=30)),
            ('rule_id.closed_early', '=', False),
        ])
        for slot in expired:
            workcenter = slot.machine_id
            if self.get_active_kiosk_downtime(workcenter):
                continue
            operator = Session.search([
                ('workcenter_id', '=', workcenter.id),
                ('role', '=', 'operator'),
                ('logout_at', '=', False),
            ], limit=1)
            if operator:
                continue
            shift_end_utc = self._current_shift_end_utc(workcenter)
            if not shift_end_utc or shift_end_utc <= slot.end_time:
                continue
            rule = self.sudo().create({
                'name': f"Kiosk downtime {workcenter.name} continued "
                        f"{self._format_local(workcenter, slot.end_time)}",
                'rule_type': 'one_time',
                'origin': 'kiosk',
                'started_by': slot.rule_id.started_by,
                'started_at': slot.rule_id.started_at,
                'event_id': slot.rule_id.event_id.id,
                'machine_ids': [(6, 0, [workcenter.id])],
                'date_start': slot.end_time,
                'date_end': shift_end_utc,
            })
            Flat.create({
                'machine_id': workcenter.id,
                'rule_id': rule.id,
                'start_time': slot.end_time,
                'end_time': shift_end_utc,
            })
            _logger.info("Kiosk downtime rolled over into the new shift for %s", workcenter.name)

    def _one_time_wanted(self):
        self.ensure_one()
        if not self.date_start or not self.date_end:
            return []
        return [{
            'machine_id': machine.id,
            'rule_id': self.id,
            'start_time': self.date_start,
            'end_time': self.date_end,
            'occurrence_start': self.date_start,
        } for machine in self.machine_ids]


class MesPlannedDowntimeLine(models.Model):
    _name = 'mes.planned.downtime.line'
    _description = 'Planned Downtime Weekly Interval'
    _order = 'weekday, hour_from'

    rule_id = fields.Many2one('mes.planned.downtime', required=True, ondelete='cascade')
    weekday = fields.Selection(WEEKDAY_SELECTION, string='Day', required=True, default='0')
    hour_from = fields.Float(string='From', default=0.0)
    hour_to = fields.Float(string='To', default=DAY_END_OF_DAY)

    @api.constrains('hour_from', 'hour_to')
    def _check_hours(self):
        for line in self:
            if not (0.0 <= line.hour_from < DAY_END_OF_DAY):
                raise ValidationError("Start time must be between 00:00 and 23:59.")
            if not (0.0 < line.hour_to <= DAY_END_OF_DAY):
                raise ValidationError("End time must be between 00:01 and 24:00.")
            if line.hour_to <= line.hour_from:
                raise ValidationError("The end time must be later than the start time.")

    def _local_bounds(self, target_date):
        self.ensure_one()
        start = datetime.combine(target_date, self._float_to_time(self.hour_from))
        if self.hour_to >= DAY_END_OF_DAY:
            end = datetime.combine(target_date + timedelta(days=1), time(0, 0))
        else:
            end = datetime.combine(target_date, self._float_to_time(self.hour_to))
        return start, end

    @api.model
    def _float_to_time(self, value):
        hours = int(value)
        minutes = int(round((value - hours) * 60))
        if minutes == 60:
            hours, minutes = hours + 1, 0
        return time(min(hours, 23), minutes)


class MesPlannedDowntimeException(models.Model):
    _name = 'mes.planned.downtime.exception'
    _description = 'Changed Planned Downtime Occurrence'
    _order = 'original_start desc'

    rule_id = fields.Many2one('mes.planned.downtime', string='Schedule', required=True, ondelete='cascade',
                              index=True)
    machine_id = fields.Many2one('mrp.workcenter', string='Machine', required=True, ondelete='cascade',
                                 index=True)
    original_start = fields.Datetime(string='Planned Start', required=True, index=True)
    original_end = fields.Datetime(string='Planned End')
    action = fields.Selection([
        ('move', 'Moved'),
        ('cancel', 'Cancelled'),
    ], string='Change', required=True, default='move')
    new_start = fields.Datetime(string='New Start')
    new_end = fields.Datetime(string='New End')

    _sql_constraints = [
        ('occurrence_uniq', 'unique(rule_id, machine_id, original_start)',
         'An occurrence can only be changed once per machine.'),
    ]


class MesFlatDowntime(models.Model):
    _name = 'mes.flat.downtime'
    _description = 'Generated Downtime Schedule'
    _order = 'start_time asc'

    machine_id = fields.Many2one('mrp.workcenter', required=True, ondelete='cascade', string='Workcenter')
    rule_id = fields.Many2one('mes.planned.downtime', required=True, ondelete='cascade', string='Downtime Rule')
    event_id = fields.Many2one('mes.event', related='rule_id.event_id', store=True, string='Downtime Event')
    kind = fields.Selection(related='rule_id.rule_type', store=True, string='Kind', index=True)
    start_time = fields.Datetime(required=True, index=True)
    end_time = fields.Datetime(required=True, index=True)
    occurrence_start = fields.Datetime(string='Planned Start', index=True,
                                       help="Start of the occurrence as the schedule planned it.")

    duration = fields.Float(compute='_compute_duration', string='Duration (Hours)')

    @api.depends('start_time', 'end_time')
    def _compute_duration(self):
        for rec in self:
            if rec.start_time and rec.end_time:
                delta = rec.end_time - rec.start_time
                rec.duration = delta.total_seconds() / 3600.0
            else:
                rec.duration = 0.0

    @api.model
    def _queue_past_changes(self, changes):
        now = fields.Datetime.now()
        Report = self.env['mes.machine.performance'].sudo()
        for workcenter, start, end in changes:
            if workcenter and start and end and start < now:
                Report._queue_recount(workcenter, start, min(end, now))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('occurrence_start') and vals.get('start_time'):
                vals['occurrence_start'] = vals['start_time']
        records = super().create(vals_list)
        records._queue_past_changes([(rec.machine_id, rec.start_time, rec.end_time) for rec in records])
        return records

    def write(self, vals):
        if not {'start_time', 'end_time', 'machine_id'} & set(vals):
            return super().write(vals)
        before = {rec.id: (rec.machine_id, rec.start_time, rec.end_time) for rec in self}
        result = super().write(vals)
        changes = []
        for rec in self:
            old_machine, old_start, old_end = before[rec.id]
            if old_machine != rec.machine_id:
                changes += [(old_machine, old_start, old_end), (rec.machine_id, rec.start_time, rec.end_time)]
            else:
                changes += [(rec.machine_id, start, end) for start, end in
                            interval_difference((old_start, old_end), (rec.start_time, rec.end_time))]
        self._queue_past_changes(changes)
        return result

    def unlink(self):
        changes = [(rec.machine_id, rec.start_time, rec.end_time) for rec in self]
        result = super().unlink()
        self._queue_past_changes(changes)
        return result


class MrpWorkcenter(models.Model):
    _inherit = 'mrp.workcenter'

    pm_active = fields.Boolean(
        string='PM', compute='_compute_pm_active', inverse='_inverse_pm_active',
        help="On while a one-time planned downtime (PM) runs on the machine; the weekly downtime schedule "
             "is not shown here. Managers can switch it in the work center list or the supervisor "
             "dashboard: on starts PM now until it is switched off or an operator logs in, also on top of "
             "scheduled downtime; off ends it now and leaves scheduled downtime as it is.")

    def _current_pm_slots(self):
        now_utc = fields.Datetime.now()
        return self.env['mes.flat.downtime'].sudo().search([
            ('machine_id', 'in', [workcenter.id for workcenter in self if isinstance(workcenter.id, int)]),
            ('rule_id.rule_type', '=', 'one_time'),
            ('start_time', '<=', now_utc),
            ('end_time', '>', now_utc),
        ])

    def _compute_pm_active(self):
        active = set(self._current_pm_slots().mapped('machine_id').ids)
        for workcenter in self:
            workcenter.pm_active = workcenter.id in active

    def _inverse_pm_active(self):
        if not self.env.user.has_group(MANAGER_GROUP):
            raise UserError(_("Only MES managers can start or stop planned downtime here."))
        Downtime = self.env['mes.planned.downtime'].sudo()
        for workcenter in self:
            slots = Downtime._active_pm_slots(workcenter)
            if workcenter.pm_active and not slots:
                Downtime.start_workcenter_pm(workcenter, self.env.user)
            elif not workcenter.pm_active and slots:
                Downtime._finish_now(slots, self.env.user.name)
