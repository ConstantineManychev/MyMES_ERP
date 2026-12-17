import calendar
from datetime import date, datetime, time, timedelta

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, UserError, ValidationError

from .mes_downtime_pattern import (
    DAY_MINUTES, WEEK_MINUTES, block_lines, chain_bounds, day_lines, overlap_seconds, pattern_covers,
    replace_chain, week_minute, week_monday, weekly_occurrences, weekly_pattern,
)
from .mes_planned_downtime import HISTORY_KEY, LOOKBACK, MANAGER_GROUP, NO_SYNC_KEY, PM_OPEN_DAYS, PM_ORIGINS, \
    PM_SYNC_KEY

LOCAL_FORMAT = '%Y-%m-%d %H:%M'
DATE_FORMAT = '%Y-%m-%d'
KINDS = ('weekly', 'one_time')
ZOOMS = ('week', 'weeks', 'months')
SCOPES = ('this', 'following', 'series')
SCHEDULE_MODES = ('replace', 'keep', 'series')
STOP_MODES = ('now', 'after_current', 'at')
PREVIEW_WEEKS = 4
PREVIEW_OCCURRENCES = 6
CONFLICT_LIMIT = 20
EVENT_SEARCH_LIMIT = 30
ONE_SECOND = timedelta(seconds=1)
MAX_OCCURRENCE = timedelta(days=7)


def parse_local(value):
    if not value:
        return None
    text = str(value).replace('T', ' ').strip()[:16]
    try:
        return datetime.strptime(text, LOCAL_FORMAT)
    except ValueError:
        raise ValidationError(_("'%s' is not a valid date and time.", value))


def parse_day(value, fallback):
    if not value:
        return fallback
    try:
        return datetime.strptime(str(value)[:10], DATE_FORMAT).date()
    except ValueError:
        return fallback


def parse_minutes(value):
    try:
        hours, minutes = str(value or '').split(':')[:2]
        total = int(hours) * 60 + int(minutes)
    except ValueError:
        raise ValidationError(_("'%s' is not a valid time.", value))
    if not 0 <= total <= DAY_MINUTES:
        raise ValidationError(_("'%s' is not a valid time.", value))
    return total


def round_hours(seconds):
    return round(seconds / 3600.0, 2)


def month_bounds(day):
    first = day.replace(day=1)
    return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])


def period_stats(items, period_start, period_end):
    stats = {kind: {'count': 0, 'seconds': 0.0, 'machines': {}} for kind in KINDS}
    for item in items:
        if item['cancelled']:
            continue
        seconds = overlap_seconds(item['start'], item['until'], period_start, period_end)
        starts_here = period_start <= item['start'] < period_end
        if not seconds and not starts_here:
            continue
        bucket = stats[item['kind']]
        machine = bucket['machines'].setdefault(item['machine_id'], {
            'id': item['machine_id'], 'name': item['machine'], 'count': 0, 'seconds': 0.0})
        if starts_here:
            bucket['count'] += 1
            machine['count'] += 1
        bucket['seconds'] += seconds
        machine['seconds'] += seconds
    return {kind: {
        'count': bucket['count'],
        'hours': round_hours(bucket['seconds']),
        'machines': [dict(id=machine['id'], name=machine['name'], count=machine['count'],
                          hours=round_hours(machine['seconds']))
                     for machine in sorted(bucket['machines'].values(),
                                           key=lambda machine: (-machine['seconds'], -machine['count'],
                                                                machine['name'] or ''))],
    } for kind, bucket in stats.items()}


class MesDowntimeCalendar(models.AbstractModel):
    _name = 'mes.downtime.calendar'
    _description = 'Planned Downtime Calendar'

    def _check_manager(self):
        if not self.env.user.has_group(MANAGER_GROUP):
            raise AccessError(_("The planned downtime calendar is available to MES managers only."))

    def _rules(self):
        return self.env['mes.planned.downtime'].sudo().with_context(active_test=False)

    def _flat(self):
        return self.env['mes.flat.downtime'].sudo()

    def _now(self):
        return fields.Datetime.now().replace(microsecond=0)

    def _to_local(self, moment):
        return self._rules()._to_local(moment)

    def _to_utc(self, local):
        return self._rules()._to_utc(local)

    def _fmt(self, moment):
        return self._to_local(moment).strftime(LOCAL_FORMAT) if moment else False

    def _parse(self, value):
        local = parse_local(value)
        return self._to_utc(local) if local else None

    def _day_start(self, day):
        return self._to_utc(datetime.combine(day, time(0, 0)))

    def _machines(self):
        return self.env['mrp.workcenter'].sudo().search(
            [('company_id', 'in', self.env.companies.ids)], order='name')

    def _machine_ids(self, values, allowed=None):
        ids = {int(machine_id) for machine_id in values or [] if machine_id}
        allowed_ids = set(allowed.ids if allowed is not None else self._machines().ids)
        return sorted(ids & allowed_ids)

    def _rule(self, rule_id, kind=None):
        rule = self._rules().browse(int(rule_id or 0)).exists()
        if not rule:
            raise UserError(_("This planned downtime no longer exists. Refresh the calendar."))
        if kind and rule.rule_type != kind:
            raise UserError(_("This action does not fit this kind of planned downtime."))
        return rule

    def _event_info(self, event):
        return {'id': event.id, 'name': event.complete_name or event.name, 'color': event.color or False} \
            if event else False

    @api.model
    def get_options(self):
        self._check_manager()
        company = self.env.company
        used = self._rules().search([('event_id', '!=', False)]).mapped('event_id')
        default = company.mes_planned_downtime_event_id
        events = (default | used).sorted(lambda event: event.complete_name or event.name or '')
        shifts = self.env['mes.shift'].sudo().search([('company_id', 'in', self.env.companies.ids)],
                                                     order='start_hour')
        now = self._now()
        return {
            'machines': [{'id': machine.id, 'name': machine.name} for machine in self._machines()],
            'events': [self._event_info(event) for event in events],
            'default_event_id': default.id or False,
            'shifts': [{'id': shift.id, 'name': shift.name, 'start_hour': shift.start_hour,
                        'duration': shift.duration} for shift in shifts],
            'today': self._to_local(now).date().strftime(DATE_FORMAT),
            'now': self._fmt(now),
            'tz': self._rules()._schedule_tz().zone,
        }

    @api.model
    def search_events(self, term=''):
        self._check_manager()
        events = self.env['mes.event'].sudo().search(
            [('complete_name', 'ilike', term or '')], limit=EVENT_SEARCH_LIMIT, order='complete_name')
        return [self._event_info(event) for event in events]

    def _view_range(self, zoom, anchor):
        if zoom == 'week':
            first = week_monday(anchor)
            return first, first + timedelta(days=6), first - timedelta(days=7), first + timedelta(days=7)
        if zoom == 'weeks':
            month_first, month_last = month_bounds(anchor)
            previous = (month_first - timedelta(days=1)).replace(day=1)
            return week_monday(month_first), week_monday(month_last) + timedelta(days=6), previous, \
                month_last + timedelta(days=1)
        return date(anchor.year, 1, 1), date(anchor.year, 12, 31), date(anchor.year - 1, 1, 1), \
            date(anchor.year + 1, 1, 1)

    @api.model
    def get_view(self, zoom='week', anchor=None, machine_ids=None, kinds=None):
        self._check_manager()
        now = self._now()
        today = self._to_local(now).date()
        zoom = zoom if zoom in ZOOMS else 'week'
        anchor_day = parse_day(anchor, today)
        kinds = [kind for kind in (kinds or KINDS) if kind in KINDS] or list(KINDS)
        machines = self._machine_ids(machine_ids) if machine_ids else []
        first, last, previous, following = self._view_range(zoom, anchor_day)
        start_utc, end_utc = self._day_start(first), self._day_start(last + timedelta(days=1))
        items = self._items(start_utc, end_utc, machines, kinds, now, with_cancelled=zoom == 'week')
        result = {
            'zoom': zoom,
            'anchor': anchor_day.strftime(DATE_FORMAT),
            'first': first.strftime(DATE_FORMAT),
            'last': last.strftime(DATE_FORMAT),
            'previous': previous.strftime(DATE_FORMAT),
            'next': following.strftime(DATE_FORMAT),
            'today': today.strftime(DATE_FORMAT),
            'now': self._fmt(now),
            'totals': period_stats(items, start_utc, end_utc),
        }
        if zoom == 'week':
            result['days'] = self._week_days(items, first, today, now)
        elif zoom == 'weeks':
            month_first, month_last = month_bounds(anchor_day)
            result['weeks'] = self._weeks(items, first, last, month_first, month_last, today)
            result['totals'] = period_stats(items, self._day_start(month_first),
                                            self._day_start(month_last + timedelta(days=1)))
        else:
            result['months'] = self._months(items, anchor_day.year, today)
        return result

    def _items(self, start_utc, end_utc, machine_ids, kinds, now, with_cancelled=False):
        domain = [('start_time', '<', end_utc), ('end_time', '>', start_utc), ('kind', 'in', kinds)]
        if machine_ids:
            domain.append(('machine_id', 'in', machine_ids))
        slots = self._flat().search(domain, order='start_time')
        exceptions = self.env['mes.planned.downtime.exception'].sudo().search([
            ('rule_id', 'in', slots.rule_id.ids),
            ('action', '=', 'move'),
            ('original_start', '>=', start_utc - LOOKBACK),
            ('original_start', '<', end_utc),
        ])
        moved = {(exception.rule_id.id, exception.machine_id.id, exception.original_start) for exception in exceptions}
        items = []
        seen = set()
        for slot in slots:
            rule = slot.rule_id
            occurrence_start = slot.occurrence_start or slot.start_time
            item = self._item(rule, slot.machine_id, slot.start_time, slot.end_time, occurrence_start, now)
            item.update(slot_id=slot.id,
                        moved=(rule.id, slot.machine_id.id, occurrence_start) in moved)
            seen.add((rule.id, slot.machine_id.id, occurrence_start))
            items.append(item)
        if 'weekly' in kinds and end_utc > now:
            items += self._projected(start_utc, end_utc, machine_ids, now, seen)
        if with_cancelled:
            items += self._cancelled(start_utc, end_utc, machine_ids, kinds, now)
        return items

    def _item(self, rule, machine, start, end, occurrence_start, now):
        open_ended = rule.rule_type == 'one_time' and rule.open_ended
        until = min(end, now) if open_ended else end
        return {
            'rule': rule,
            'kind': rule.rule_type,
            'machine_id': machine.id,
            'machine': machine.name,
            'start': start,
            'end': end,
            'until': max(until, start),
            'occurrence_start': occurrence_start,
            'open_ended': open_ended,
            'slot_id': False,
            'projected': False,
            'cancelled': False,
            'moved': False,
        }

    def _projected(self, start_utc, end_utc, machine_ids, now, seen):
        domain = [
            ('rule_type', '=', 'weekly'),
            ('active', '=', True),
            '|', ('active_until', '=', False), ('active_until', '>', max(start_utc, now)),
        ]
        if machine_ids:
            domain.append(('machine_ids', 'in', machine_ids))
        items = []
        machines = self.env['mrp.workcenter'].sudo()
        for rule in self._rules().search(domain):
            exceptions = {(exception.machine_id.id, exception.original_start) for exception in rule.exception_ids
                          if exception.action == 'move'}
            for wanted in rule._weekly_wanted(max(start_utc - LOOKBACK, now), end_utc):
                key = (rule.id, wanted['machine_id'], wanted['occurrence_start'])
                if key in seen or wanted['end_time'] <= start_utc:
                    continue
                if machine_ids and wanted['machine_id'] not in machine_ids:
                    continue
                item = self._item(rule, machines.browse(wanted['machine_id']), wanted['start_time'],
                                  wanted['end_time'], wanted['occurrence_start'], now)
                item.update(projected=True,
                            moved=(wanted['machine_id'], wanted['occurrence_start']) in exceptions)
                items.append(item)
        return items

    def _cancelled(self, start_utc, end_utc, machine_ids, kinds, now):
        if 'weekly' not in kinds:
            return []
        domain = [
            ('action', '=', 'cancel'),
            ('original_start', '<', end_utc),
            ('original_start', '>=', start_utc - LOOKBACK),
        ]
        if machine_ids:
            domain.append(('machine_id', 'in', machine_ids))
        items = []
        for exception in self.env['mes.planned.downtime.exception'].sudo().search(domain):
            end = exception.original_end or exception.original_start + ONE_SECOND
            if end <= start_utc:
                continue
            item = self._item(exception.rule_id, exception.machine_id, exception.original_start, end,
                              exception.original_start, now)
            item['cancelled'] = True
            items.append(item)
        return items

    def _status(self, item, now):
        if item['cancelled']:
            return 'cancelled'
        if item['open_ended']:
            return 'running' if item['start'] <= now else 'future'
        if item['end'] <= now:
            return 'past'
        return 'running' if item['start'] <= now else 'future'

    def _week_days(self, items, first, today, now):
        days = []
        for index in range(7):
            day = first + timedelta(days=index)
            day_start, day_end = self._day_start(day), self._day_start(day + timedelta(days=1))
            groups = {}
            for item in items:
                shown_end = item['until'] if item['open_ended'] else item['end']
                touches = item['start'] < day_end and (
                    shown_end > day_start or (shown_end == item['start'] and day_start <= item['start']))
                if not touches:
                    continue
                rule = item['rule']
                key = (rule.id, item['occurrence_start'], item['start'], item['end'], item['cancelled'])
                group = groups.get(key)
                if not group:
                    group = groups[key] = {
                        'key': '|'.join([str(rule.id), fields.Datetime.to_string(item['occurrence_start']),
                                         fields.Datetime.to_string(item['start']),
                                         fields.Datetime.to_string(item['end']), str(int(item['cancelled']))]),
                        'rule_id': rule.id,
                        'rule_name': rule.name,
                        'rule_active': rule.active,
                        'kind': item['kind'],
                        'origin': rule.origin,
                        'event': self._event_info(rule.event_id),
                        'occurrence_start': fields.Datetime.to_string(item['occurrence_start']),
                        'start': self._fmt(item['start']),
                        'end': False if item['open_ended'] else self._fmt(item['end']),
                        'starts_before': item['start'] < day_start,
                        'ends_after': not item['open_ended'] and item['end'] > day_end,
                        'status': self._status(item, now),
                        'projected': item['projected'],
                        'moved': item['moved'],
                        'open_ended': item['open_ended'],
                        'cancelled': item['cancelled'],
                        'hours': round_hours((item['until'] - item['start']).total_seconds()),
                        'machines': [],
                    }
                group['machines'].append({'id': item['machine_id'], 'name': item['machine'],
                                          'slot_id': item['slot_id']})
                group['projected'] = group['projected'] and item['projected']
            listed = {kind: [] for kind in KINDS}
            for group in sorted(groups.values(), key=lambda group: (group['start'], group['rule_name'] or '')):
                group['machines'].sort(key=lambda machine: machine['name'] or '')
                group['count'] = len(group['machines'])
                listed[group['kind']].append(group)
            days.append({
                'date': day.strftime(DATE_FORMAT),
                'is_today': day == today,
                'is_past': day < today,
                'groups': listed,
            })
        return days

    def _weeks(self, items, first, last, month_first, month_last, today):
        weeks = []
        monday = first
        while monday <= last:
            sunday = monday + timedelta(days=6)
            stats = period_stats(items, self._day_start(monday), self._day_start(monday + timedelta(days=7)))
            weeks.append(dict(
                stats,
                start=monday.strftime(DATE_FORMAT),
                end=sunday.strftime(DATE_FORMAT),
                number=monday.isocalendar()[1],
                is_current=monday <= today <= sunday,
                outside=sunday < month_first or monday > month_last,
            ))
            monday += timedelta(days=7)
        return weeks

    def _months(self, items, year, today):
        months = []
        for month in range(1, 13):
            first, last = month_bounds(date(year, month, 1))
            stats = period_stats(items, self._day_start(first), self._day_start(last + timedelta(days=1)))
            months.append(dict(
                stats,
                start=first.strftime(DATE_FORMAT),
                month=month,
                is_current=first <= today <= last,
            ))
        return months

    def _chains(self, lines):
        return [chain_bounds(offset, length) for offset, length in weekly_pattern(lines)]

    def _rule_lines(self, rule):
        return [(int(line.weekday), line.hour_from, line.hour_to) for line in rule.weekly_line_ids]

    def _line_commands(self, lines):
        return [(5, 0, 0)] + [(0, 0, {'weekday': str(weekday), 'hour_from': hour_from, 'hour_to': hour_to})
                              for weekday, hour_from, hour_to in lines]

    def _running_slots(self, rule, now):
        return self._flat().search([('rule_id', '=', rule.id), ('start_time', '<=', now), ('end_time', '>', now)])

    def _started(self, rule, moment):
        return bool(self._flat().search_count([('rule_id', '=', rule.id), ('start_time', '<', moment)]))

    def _rule_ref(self, rule):
        return {'id': rule.id, 'name': rule.name, 'active_from': self._fmt(rule.active_from),
                'active_until': self._fmt(rule.active_until)}

    def _rule_info(self, rule):
        now = self._now()
        running = self._running_slots(rule, now)
        successors = self._rules().search([('predecessor_id', '=', rule.id)], order='active_from')
        return {
            'id': rule.id,
            'name': rule.name,
            'kind': rule.rule_type,
            'origin': rule.origin,
            'active': rule.active,
            'event': self._event_info(rule.event_id),
            'machines': [{'id': machine.id, 'name': machine.name} for machine in rule.machine_ids],
            'chains': self._chains(self._rule_lines(rule)) if rule.rule_type == 'weekly' else [],
            'active_from': self._fmt(rule.active_from),
            'active_until': self._fmt(rule.active_until),
            'date_start': self._fmt(rule.date_start),
            'date_end': False if rule.open_ended else self._fmt(rule.date_end),
            'open_ended': rule.open_ended,
            'started_by': rule.started_by or False,
            'finished_by': rule.finished_by or False,
            'started': self._started(rule, now),
            'running': {'start': self._fmt(min(running.mapped('start_time'))),
                        'end': self._fmt(max(running.mapped('end_time')))} if running else False,
            'predecessor': self._rule_ref(rule.predecessor_id) if rule.predecessor_id else False,
            'successors': [self._rule_ref(successor) for successor in successors],
            'exceptions': len(rule.exception_ids),
        }

    @api.model
    def get_rule(self, rule_id):
        self._check_manager()
        return self._rule_info(self._rule(rule_id))

    def _sync_occurrence(self, rule, original):
        if original < rule._slot_horizon_utc():
            rule._sync_slots(from_utc=original, until_utc=original + ONE_SECOND)

    def _sync_series(self, rule):
        now = self._now()
        first_slot = self._flat().search([('rule_id', '=', rule.id)], order='occurrence_start', limit=1)
        moments = [moment for moment in (rule.active_from, first_slot.occurrence_start or first_slot.start_time,
                                         now) if moment]
        rule._sync_slots(from_utc=min(moments), until_utc=rule._slot_horizon_utc())

    def _planned_occurrence(self, rule, original):
        for start, end in rule._weekly_occurrences(original, original + ONE_SECOND):
            return start, end
        raise UserError(_("This occurrence is not part of the schedule any more. Refresh the calendar."))

    def _chain_at(self, rule, original):
        pattern = rule._weekly_pattern()
        local = self._to_local(original)
        for local_start, local_end, offset in weekly_occurrences(pattern, local.date() - timedelta(days=7),
                                                                 local.date() + timedelta(days=7)):
            if local_start <= local < local_end:
                return offset, int((local_end - local_start).total_seconds() // 60)
        raise UserError(_("This occurrence is not part of the schedule any more. Refresh the calendar."))

    def _moved_lines(self, rule, original, local_start, local_end):
        offset, length = self._chain_at(rule, original)
        new_length = int((local_end - local_start).total_seconds() // 60)
        if not 0 < new_length <= WEEK_MINUTES:
            raise ValidationError(_("A regular downtime lasts at most one week."))
        kept, added = replace_chain(self._rule_lines(rule), offset, length, week_minute(local_start), new_length)
        return kept + added

    def _fork(self, rule, at, lines=None, machine_ids=None, name=None, event_id=None):
        if rule.active_until and rule.active_until <= at:
            raise UserError(_("'%s' already stops before this moment.", rule.name))
        horizon = rule._slot_horizon_utc()
        successor = rule.with_context(**{NO_SYNC_KEY: True}).copy({
            'name': name or rule.name,
            'event_id': event_id or rule.event_id.id,
            'machine_ids': [(6, 0, machine_ids or rule.machine_ids.ids)],
            'weekly_line_ids': self._line_commands(lines if lines is not None else self._rule_lines(rule))[1:],
            'active_from': at,
            'active_until': rule.active_until,
            'predecessor_id': rule.id,
            'active': True,
        }).with_context(**{NO_SYNC_KEY: False})
        rule.exception_ids.filtered(lambda exception: exception.original_start >= at).write(
            {'rule_id': successor.id})
        rule.with_context(**{NO_SYNC_KEY: True}).write({'active_until': at})
        rule._sync_slots(definition=False, from_utc=at - LOOKBACK, until_utc=horizon)
        successor._sync_slots(from_utc=at, until_utc=horizon)
        return successor

    def _rewrite(self, rule, values, series):
        rule.with_context(**{NO_SYNC_KEY: True}).write(values)
        if series:
            self._sync_series(rule)
        else:
            rule._sync_slots()

    def _split_one_time(self, rule, machine_ids):
        own = rule.with_context(**{NO_SYNC_KEY: True}).copy({
            'name': rule.name,
            'machine_ids': [(6, 0, machine_ids)],
        })
        rule.with_context(**{NO_SYNC_KEY: True}).write({'machine_ids': [(3, machine_id) for machine_id in machine_ids]})
        self._flat().search([('rule_id', '=', rule.id), ('machine_id', 'in', machine_ids)]).write(
            {'rule_id': own.id})
        return own.with_context(**{NO_SYNC_KEY: False})

    def _subset(self, rule, machine_ids):
        chosen = self._machine_ids(machine_ids, rule.machine_ids) if machine_ids else rule.machine_ids.ids
        if not chosen:
            raise UserError(_("Choose at least one machine."))
        return chosen

    def _one_time_values(self, rule, start, end, name=None, event_id=None):
        if not start:
            raise ValidationError(_("Set when the downtime starts."))
        if end and end <= start:
            raise ValidationError(_("The downtime must end after it starts."))
        now = self._now()
        values = {
            'date_start': start,
            'date_end': end or max(now, start) + timedelta(days=PM_OPEN_DAYS),
            'open_ended': not end,
        }
        if name:
            values['name'] = name
        if event_id:
            values['event_id'] = int(event_id)
        if rule.origin in PM_ORIGINS:
            values.update({
                'started_at': start,
                'finished_at': end or False,
                'closed_early': bool(end),
                'finished_by': (rule.finished_by or self.env.user.name) if end else False,
            })
        return values

    @api.model
    def save_one_time(self, rule_id, values):
        self._check_manager()
        rule = self._rule(rule_id, 'one_time')
        chosen = self._subset(rule, values.get('machine_ids'))
        start, end = self._parse(values.get('start')), self._parse(values.get('end'))
        if set(chosen) != set(rule.machine_ids.ids):
            rule = self._split_one_time(rule, chosen)
        rule.with_context(**{PM_SYNC_KEY: True}).write(
            self._one_time_values(rule, start, end, values.get('name'), values.get('event_id')))
        rule._sync_slots()
        return {'rule_id': rule.id}

    @api.model
    def save_occurrence(self, rule_id, occurrence_start, values):
        self._check_manager()
        rule = self._rule(rule_id, 'weekly')
        original = fields.Datetime.to_datetime(occurrence_start)
        local_start, local_end = parse_local(values.get('start')), parse_local(values.get('end'))
        if not local_start or not local_end or local_end <= local_start:
            raise ValidationError(_("The downtime must end after it starts."))
        if local_end - local_start > MAX_OCCURRENCE:
            raise ValidationError(_("A regular downtime lasts at most one week."))
        scope = values.get('scope') if values.get('scope') in SCOPES else 'this'
        planned_start, planned_end = self._planned_occurrence(rule, original)
        if scope == 'this':
            self._move_occurrence(rule, original, planned_end, self._subset(rule, values.get('machine_ids')),
                                  self._to_utc(local_start), self._to_utc(local_end))
            return {'rule_id': rule.id}
        lines = self._moved_lines(rule, original, local_start, local_end)
        if scope == 'series' or not self._started(rule, original):
            self._rewrite(rule, {'weekly_line_ids': self._line_commands(lines)}, series=True)
            return {'rule_id': rule.id}
        return {'rule_id': self._fork(rule, original, lines=lines).id}

    def _move_occurrence(self, rule, original, planned_end, machine_ids, start, end):
        Exception = self.env['mes.planned.downtime.exception'].sudo()
        current = {exception.machine_id.id: exception for exception in Exception.search([
            ('rule_id', '=', rule.id), ('original_start', '=', original), ('machine_id', 'in', machine_ids)])}
        back_to_plan = start == original and end == planned_end
        for machine_id in machine_ids:
            exception = current.get(machine_id)
            if back_to_plan:
                exception and exception.unlink()
                continue
            values = {'action': 'move', 'new_start': start, 'new_end': end, 'original_end': planned_end}
            if exception:
                exception.write(values)
            else:
                Exception.create(dict(values, rule_id=rule.id, machine_id=machine_id, original_start=original))
        self._sync_occurrence(rule, original)

    @api.model
    def delete_occurrence(self, rule_id, occurrence_start, machine_ids=None):
        self._check_manager()
        rule = self._rule(rule_id)
        chosen = self._subset(rule, machine_ids)
        if rule.rule_type == 'one_time':
            if set(chosen) == set(rule.machine_ids.ids):
                rule.with_context(**{HISTORY_KEY: True}).unlink()
                return {'rule_id': False}
            rule.write({'machine_ids': [(3, machine_id) for machine_id in chosen]})
            return {'rule_id': rule.id}
        original = fields.Datetime.to_datetime(occurrence_start)
        _planned_start, planned_end = self._planned_occurrence(rule, original)
        Exception = self.env['mes.planned.downtime.exception'].sudo()
        current = {exception.machine_id.id: exception for exception in Exception.search([
            ('rule_id', '=', rule.id), ('original_start', '=', original), ('machine_id', 'in', chosen)])}
        for machine_id in chosen:
            values = {'action': 'cancel', 'original_end': planned_end, 'new_start': False, 'new_end': False}
            if machine_id in current:
                current[machine_id].write(values)
            else:
                Exception.create(dict(values, rule_id=rule.id, machine_id=machine_id, original_start=original))
        self._sync_occurrence(rule, original)
        return {'rule_id': rule.id}

    @api.model
    def restore_occurrence(self, rule_id, occurrence_start, machine_ids=None):
        self._check_manager()
        rule = self._rule(rule_id, 'weekly')
        original = fields.Datetime.to_datetime(occurrence_start)
        domain = [('rule_id', '=', rule.id), ('original_start', '=', original)]
        if machine_ids:
            domain.append(('machine_id', 'in', [int(machine_id) for machine_id in machine_ids]))
        self.env['mes.planned.downtime.exception'].sudo().search(domain).unlink()
        self._sync_occurrence(rule, original)
        return {'rule_id': rule.id}

    def _chain_lines(self, chains):
        lines = []
        for chain in chains or []:
            lines += block_lines(int(chain['from_day']), parse_minutes(chain['from_time']),
                                 int(chain['to_day']), parse_minutes(chain['to_time']))
        if not lines:
            raise ValidationError(_("Add at least one downtime period to the week."))
        return lines

    @api.model
    def save_schedule(self, rule_id, values, mode=False):
        self._check_manager()
        rule = self._rule(rule_id, 'weekly')
        lines = self._chain_lines(values['chains']) if 'chains' in values else self._rule_lines(rule)
        machine_ids = self._machine_ids(values['machine_ids']) if 'machine_ids' in values else rule.machine_ids.ids
        if not machine_ids:
            raise UserError(_("Choose at least one machine."))
        plain = {'name': values.get('name') or rule.name,
                 'event_id': int(values.get('event_id') or rule.event_id.id or 0) or False}
        same_pattern = weekly_pattern(lines) == rule._weekly_pattern()
        if same_pattern and set(machine_ids) == set(rule.machine_ids.ids):
            rule.write(plain)
            return {'rule_id': rule.id}
        now = self._now()
        definition = dict(plain, machine_ids=[(6, 0, machine_ids)], weekly_line_ids=self._line_commands(lines))
        if mode == 'series' or not self._started(rule, now):
            self._rewrite(rule, definition, series=mode == 'series')
            return {'rule_id': rule.id}
        running = self._running_slots(rule, now)
        at = now
        if running:
            if mode not in ('replace', 'keep'):
                local_now = self._to_local(now)
                return {
                    'needs_choice': True,
                    'running': {'start': self._fmt(min(running.mapped('start_time'))),
                                'end': self._fmt(max(running.mapped('end_time')))},
                    'covers_now': pattern_covers(weekly_pattern(lines), local_now),
                }
            if mode == 'keep':
                at = max(running.mapped('end_time'))
        successor = self._fork(rule, at, lines=lines, machine_ids=machine_ids, name=plain['name'],
                               event_id=plain['event_id'])
        return {'rule_id': successor.id}

    @api.model
    def stop_rule(self, rule_id, mode='now', at=None):
        self._check_manager()
        rule = self._rule(rule_id)
        now = self._now()
        mode = mode if mode in STOP_MODES else 'now'
        running = self._running_slots(rule, now)
        if rule.rule_type == 'one_time':
            if not running:
                raise UserError(_("This downtime is not running now."))
            if rule.origin in PM_ORIGINS:
                self._rules()._finish_now(running, self.env.user.name)
            else:
                rule.with_context(**{PM_SYNC_KEY: True}).write(
                    {'date_end': max(now, rule.date_start + ONE_SECOND), 'open_ended': False})
                rule._sync_slots()
            return {'rule_id': rule.id}
        if mode == 'at':
            moment = self._parse(at)
            if not moment:
                raise ValidationError(_("Set when the schedule stops."))
        elif mode == 'after_current' and running:
            moment = max(running.mapped('end_time'))
        else:
            moment = now
        if rule.active_from and moment <= rule.active_from:
            rule.write({'active': False})
            return {'rule_id': rule.id}
        rule.write({'active_until': moment})
        return {'rule_id': rule.id}

    def _new_lines(self, values):
        if values.get('weekly_mode') == 'block':
            block = values.get('block') or {}
            return block_lines(int(block.get('from_day') or 0), parse_minutes(block.get('from_time')),
                               int(block.get('to_day') or 0), parse_minutes(block.get('to_time')))
        days = [int(day) for day in values.get('days') or [] if str(day).isdigit() and 0 <= int(day) <= 6]
        if not days:
            raise ValidationError(_("Choose at least one day of the week."))
        return day_lines(days, parse_minutes(values.get('time_from')), parse_minutes(values.get('time_to')))

    def _new_definition(self, values):
        kind = values.get('kind')
        if kind not in KINDS:
            raise ValidationError(_("Choose a one-time or a regular downtime."))
        machine_ids = self._machine_ids(values.get('machine_ids'))
        if not machine_ids:
            raise UserError(_("Choose at least one machine."))
        event_id = int(values.get('event_id') or 0) or self._rules()._default_downtime_event_id()
        definition = {
            'name': (values.get('name') or '').strip() or _("Planned downtime"),
            'rule_type': kind,
            'origin': 'manual',
            'machine_ids': [(6, 0, machine_ids)],
            'event_id': event_id,
        }
        if kind == 'one_time':
            start, end = self._parse(values.get('start')), self._parse(values.get('end'))
            definition.update(self._one_time_values(self._rules(), start, end))
            return definition, machine_ids, [(start, definition['date_end'])]
        lines = self._new_lines(values)
        active_from = self._parse(values.get('active_from')) or self._now()
        active_until = self._parse(values.get('active_until'))
        if active_until and active_until <= active_from:
            raise ValidationError(_("The schedule must stop working after it starts."))
        definition.update({
            'weekly_line_ids': self._line_commands(lines)[1:],
            'active_from': active_from,
            'active_until': active_until or False,
        })
        return definition, machine_ids, self._pattern_preview(lines, active_from, active_until)

    def _pattern_preview(self, lines, active_from, active_until):
        pattern = weekly_pattern(lines)
        local_from = self._to_local(active_from)
        occurrences = []
        for local_start, local_end, _offset in weekly_occurrences(
                pattern, local_from.date(), local_from.date() + timedelta(weeks=PREVIEW_WEEKS)):
            start = max(self._to_utc(local_start), active_from)
            end = min(self._to_utc(local_end), active_until) if active_until else self._to_utc(local_end)
            if start < end:
                occurrences.append((start, end))
        return sorted(occurrences)

    def _conflicts(self, machine_ids, occurrences):
        if not occurrences:
            return []
        window_start = min(start for start, _end in occurrences)
        window_end = max(end for _start, end in occurrences)
        slots = self._flat().search([
            ('machine_id', 'in', machine_ids),
            ('start_time', '<', window_end),
            ('end_time', '>', window_start),
        ], order='start_time')
        return [slot for slot in slots
                if any(slot.start_time < end and slot.end_time > start for start, end in occurrences)]

    @api.model
    def preview_new(self, values):
        self._check_manager()
        definition, machine_ids, occurrences = self._new_definition(values)
        conflicts = self._conflicts(machine_ids, occurrences)
        chains = self._chains([(int(cmd[2]['weekday']), cmd[2]['hour_from'], cmd[2]['hour_to'])
                               for cmd in definition.get('weekly_line_ids', [])])
        return {
            'machine_count': len(machine_ids),
            'chains': chains,
            'weekly_hours': round(sum(chain['minutes'] for chain in chains) / 60.0, 2),
            'occurrences': [{'start': self._fmt(start), 'end': self._fmt(end)}
                            for start, end in occurrences[:PREVIEW_OCCURRENCES]],
            'open_ended': bool(definition.get('open_ended')),
            'conflict_count': len(conflicts),
            'conflicts': [{
                'machine': slot.machine_id.name,
                'rule': slot.rule_id.name,
                'kind': slot.kind,
                'start': self._fmt(slot.start_time),
                'end': self._fmt(slot.end_time),
            } for slot in conflicts[:CONFLICT_LIMIT]],
        }

    @api.model
    def create_new(self, values):
        self._check_manager()
        definition, _machine_ids, occurrences = self._new_definition(values)
        rule = self._rules().with_context(**{NO_SYNC_KEY: True}).create(definition).with_context(
            **{NO_SYNC_KEY: False})
        if rule.rule_type == 'weekly':
            rule._sync_slots(from_utc=min(rule.active_from, self._now()), until_utc=rule._slot_horizon_utc())
        else:
            rule._sync_slots()
        first = min((start for start, _end in occurrences), default=self._now())
        return {'rule_id': rule.id, 'anchor': self._to_local(first).date().strftime(DATE_FORMAT)}

    @api.model
    def open_rule(self, rule_id):
        self._check_manager()
        rule = self._rule(rule_id)
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'mes.planned.downtime',
            'res_id': rule.id,
            'views': [[False, 'form']],
            'target': 'current',
            'context': {'active_test': False},
        }
