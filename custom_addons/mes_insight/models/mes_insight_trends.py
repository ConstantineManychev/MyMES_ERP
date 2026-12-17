from datetime import timedelta

import pytz

from odoo import models, fields, api

from ..tools.insight_math import MODULE_PATTERN, direction, median, mentions_wheel, slope

MIN_RUNTIME_SEC = 30 * 60
MAX_SUBJECTS = 5
MIN_CHANGE_PCT = 20.0
MAIN_SHARE = 0.6
MAX_SHIFTS = 6
LONG_SHARE = 0.15
AROUND_HOURS = 30
LONG_LIMIT = 2
QUIET_RUN_HOURS = 1.5
FADED_SHARE = 0.3


class MesInsightEngine(models.AbstractModel):
    _inherit = 'mes.insight.engine'

    @api.model
    def _closed_shift_facts(self, machine, start, end, include_open=False):
        anomaly = self.env['mes.anomaly.report'].sudo()
        now = fields.Datetime.now()
        settled = min(end, self._settled_before())
        docs = self.env['mes.machine.performance'].sudo().search([
            ('machine_id', '=', machine.id), ('shift_id', '!=', False),
            ('date', '>=', (start - timedelta(days=1)).date()), ('date', '<=', end.date())])
        windows = {doc.id: anomaly._doc_window(doc) for doc in docs}
        chosen = []
        for doc in docs:
            window_start, window_end = windows[doc.id]
            if window_start < start:
                continue
            if window_end <= settled:
                chosen.append(doc.id)
            elif include_open and window_start < now:
                windows[doc.id] = (window_start, min(window_end, now))
                chosen.append(doc.id)
        docs = docs.browse(chosen)
        facts = self._doc_facts(machine, docs, windows, now if include_open else settled) if docs else {}
        ordered = [doc for doc in docs.sorted(lambda doc: windows[doc.id][0])
                   if facts[doc.id]['runtime'] >= MIN_RUNTIME_SEC]
        return ordered, windows, facts

    @api.model
    def _aggregate(self, docs, facts):
        total = {'runtime': 0.0, 'stops': {}, 'waste': {}, 'unaccounted': 0.0, 'unaccounted_runtime': 0.0,
                 'good': 0.0, 'machine_waste': 0.0, 'output_known': False}
        for doc in docs:
            fact = facts[doc.id]
            total['runtime'] += fact['runtime']
            if fact.get('good') is not None:
                total['good'] += fact['good']
                total['machine_waste'] += fact.get('machine_waste') or 0.0
                total['output_known'] = True
            for event_id, (count, seconds) in fact['stops'].items():
                previous = total['stops'].get(event_id, (0, 0.0))
                total['stops'][event_id] = (previous[0] + count, previous[1] + seconds)
            for count_id, qty in fact['waste'].items():
                total['waste'][count_id] = total['waste'].get(count_id, 0.0) + qty
            if fact['unaccounted'] is not None:
                total['unaccounted'] += fact['unaccounted']
                total['unaccounted_runtime'] += fact['runtime']
        return total

    @api.model
    def _subject_rates(self, total, kind, subject_id):
        hours = total['runtime'] / 3600.0
        if not hours:
            return None
        if kind == 'stop':
            count, seconds = total['stops'].get(subject_id, (0, 0.0))
            return {'stops': count, 'stops_per_hour': round(count / hours, 3),
                    'downtime_min_per_hour': round(seconds / 60.0 / hours, 2)}
        if kind == 'waste':
            qty = total['waste'].get(subject_id, 0.0)
            return {'pieces': round(qty), 'pieces_per_hour': round(qty / hours, 2)}
        unaccounted_hours = total['unaccounted_runtime'] / 3600.0
        if not unaccounted_hours:
            return None
        return {'pieces': round(total['unaccounted']), 'pieces_per_hour': round(total['unaccounted'] / unaccounted_hours, 2)}

    @api.model
    def _subject_name(self, kind, subject_id):
        if kind == 'stop':
            return self.env['mes.event'].sudo().browse(subject_id).complete_name
        if kind == 'waste':
            return self.env['mes.counts'].sudo().browse(subject_id).complete_name
        return 'Unaccounted loss'

    @api.model
    def _changes(self, machine, hours, compare_days, limit, operators=False):
        company = machine.company_id or self.env.company
        limits = self._limits(company)
        _ignored, routine = self.env['mes.event']._insight_roles()
        routine_rate = company.mes_insight_routine_per_hour or 0.0
        now = fields.Datetime.now()
        recent_start = now - timedelta(hours=hours)
        previous_start = recent_start - timedelta(days=compare_days)
        docs, windows, facts = self._closed_shift_facts(machine, previous_start, now, include_open=True)
        recent_docs = [doc for doc in docs if windows[doc.id][0] >= recent_start]
        previous_docs = [doc for doc in docs if windows[doc.id][0] < recent_start and windows[doc.id][1] < now]
        recent, previous = self._aggregate(recent_docs, facts), self._aggregate(previous_docs, facts)
        result = {'machine': machine.name, 'recent_run_hours': round(recent['runtime'] / 3600.0, 1),
                  'worse': [], 'better': []}
        if not recent_docs or not previous_docs:
            result['note'] = 'not enough shifts with run time in one of the two periods'
            return result
        recent_hours = recent['runtime'] / 3600.0
        keys = {('stop', key) for key in set(recent['stops']) | set(previous['stops'])}
        keys |= {('waste', key) for key in set(recent['waste']) | set(previous['waste'])}
        keys.add(('unaccounted', 0))
        rows = []
        for kind, subject_id in keys:
            now_rates = self._subject_rates(recent, kind, subject_id)
            before_rates = self._subject_rates(previous, kind, subject_id)
            if now_rates is None or before_rates is None:
                continue
            if kind == 'stop':
                base, value = before_rates['stops_per_hour'], now_rates['stops_per_hour']
                if subject_id in routine and max(base, value) < routine_rate:
                    continue
                extra = (value - base) * recent_hours
                size = abs(extra) / max(limits['stops'], 1.0)
            else:
                base, value = before_rates['pieces_per_hour'], now_rates['pieces_per_hour']
                extra = (value - base) * recent_hours
                size = abs(extra) / max(limits['pieces'], 1.0)
            if size < 1.0 or (base > 0 and abs(value - base) / base * 100.0 < MIN_CHANGE_PCT):
                continue
            rows.append((size, extra, kind, subject_id, base, value))
        rows.sort(key=lambda item: -item[0])
        result['totals'] = self._totals(recent, previous)
        shown = {(row[2], row[3]) for row in rows[:limit * 2]}
        result['long_running'] = self._long_running(recent, previous, routine, routine_rate, limits, shown)
        for side, chosen in (('worse', [row for row in rows if row[1] > 0][:limit]),
                             ('better', [row for row in rows if row[1] < 0][:limit])):
            for size, _extra, kind, subject_id, base, value in chosen:
                row = {'subject': self._subject_name(kind, subject_id), 'kind': kind,
                       'unit': 'stops per run hour' if kind == 'stop' else 'pieces per run hour',
                       'now': round(value, 2), 'usual': round(base, 2),
                       'times_usual': round(value / base, 1) if base else None,
                       'severity': round(size, 1)}
                row.update(self._change_details(machine, kind, subject_id, recent_docs, windows, facts, operators))
                result[side].append(row)
        return result

    @api.model
    def _machine_rates(self, total):
        hours = total['runtime'] / 3600.0
        if not hours:
            return None
        rates = {'stops_per_run_hour': round(sum(count for count, _seconds in total['stops'].values()) / hours, 2)}
        if total['output_known'] and total['good'] + total['machine_waste'] > 0:
            rates['yield_pct'] = round(total['good'] / (total['good'] + total['machine_waste']) * 100.0, 1)
            rates['waste_per_run_hour'] = round(total['machine_waste'] / hours, 1)
        return rates

    @api.model
    def _totals(self, recent, previous):
        now, usual = self._machine_rates(recent), self._machine_rates(previous)
        if not now or not usual:
            return None
        totals = {'now': now, 'usual_7_days': usual}
        if usual['stops_per_run_hour']:
            totals['stops_change_pct'] = round(
                (now['stops_per_run_hour'] - usual['stops_per_run_hour']) / usual['stops_per_run_hour'] * 100.0)
        if 'yield_pct' in now and 'yield_pct' in usual:
            totals['yield_change_points'] = round(now['yield_pct'] - usual['yield_pct'], 1)
        return totals

    @api.model
    def _long_running(self, recent, previous, routine, routine_rate, limits, shown):
        rows = []
        recent_hours, previous_hours = recent['runtime'] / 3600.0, previous['runtime'] / 3600.0
        if not recent_hours or not previous_hours:
            return []
        recent_stops = sum(count for count, _seconds in recent['stops'].values()) or 1
        previous_stops = sum(count for count, _seconds in previous['stops'].values()) or 1
        for event_id, (count, _seconds) in recent['stops'].items():
            before = previous['stops'].get(event_id, (0, 0.0))[0]
            now_rate, before_rate = count / recent_hours, before / previous_hours
            if ('stop', event_id) in shown or (event_id in routine and min(now_rate, before_rate) < routine_rate):
                continue
            share_now, share_before = count / recent_stops, before / previous_stops
            if min(share_now, share_before) >= LONG_SHARE and min(now_rate, before_rate) * 8 >= limits['stops']:
                rows.append((min(share_now, share_before), {
                    'subject': self._subject_name('stop', event_id), 'unit': 'stops per run hour',
                    'now': round(now_rate, 2), 'last_7_days': round(before_rate, 2),
                    'share_of_machine_stops_pct': round(share_now * 100.0)}))
        machine_waste_now = recent['machine_waste'] or sum(recent['waste'].values()) or 1.0
        machine_waste_before = previous['machine_waste'] or sum(previous['waste'].values()) or 1.0
        for count_id, qty in recent['waste'].items():
            before = previous['waste'].get(count_id, 0.0)
            if ('waste', count_id) in shown:
                continue
            share_now, share_before = qty / machine_waste_now, before / machine_waste_before
            if min(share_now, share_before) >= LONG_SHARE and min(qty / recent_hours, before / previous_hours) * 8 \
                    >= limits['pieces']:
                rows.append((min(share_now, share_before), {
                    'subject': self._subject_name('waste', count_id), 'unit': 'pieces per run hour',
                    'now': round(qty / recent_hours, 1), 'last_7_days': round(before / previous_hours, 1),
                    'share_of_machine_waste_pct': round(share_now * 100.0)}))
        rows.sort(key=lambda item: -item[0])
        return [row for _share, row in rows[:LONG_LIMIT]]

    @api.model
    def _around(self, machine, moment, wheels=(), shifts=2):
        docs, windows, facts = self._closed_shift_facts(machine, moment - timedelta(hours=AROUND_HOURS),
                                                        min(moment + timedelta(hours=AROUND_HOURS),
                                                            fields.Datetime.now()), include_open=True)
        before = [doc for doc in docs if windows[doc.id][1] <= moment][-shifts:]
        after = [doc for doc in docs if windows[doc.id][0] >= moment][:shifts]
        current = [doc for doc in docs if windows[doc.id][0] < moment < windows[doc.id][1]]
        counts = self.env['mes.counts'].sudo().browse(
            list({count_id for doc in docs for count_id in facts[doc.id]['waste']})).exists()
        wheel_counts = {wheel: {count.id for count in counts if mentions_wheel(count.name, wheel)
                                and not MODULE_PATTERN.search(count.name or '')} for wheel in wheels}

        def summary(chosen):
            if not chosen:
                return None
            total = self._aggregate(chosen, facts)
            rates = self._machine_rates(total) or {}
            hours = total['runtime'] / 3600.0
            for wheel, ids in wheel_counts.items():
                if ids and hours:
                    rates['wheel_%s_waste_per_run_hour' % wheel] = round(
                        sum(total['waste'].get(count_id, 0.0) for count_id in ids) / hours, 1)
            rates['shifts'] = [self._shift_label(doc, windows[doc.id]) for doc in chosen]
            return rates

        result = {'before': summary(before), 'after': summary(after)}
        if current:
            result['shift_of_the_work'] = self._shift_label(current[0], windows[current[0].id])
        if not result['after']:
            result['note'] = 'no shift after the work yet'
        return result

    @api.model
    def _shift_label(self, doc, window):
        label = '%s %s' % (fields.Date.to_string(doc.date), doc.shift_id.name or '')
        return label + (' (running now)' if window[1] >= fields.Datetime.now() - timedelta(minutes=1) else '')

    @api.model
    def _shift_operators(self, machine, window):
        entries = self.env['mes.performance.login.entry'].sudo().search([
            ('workcenter_id', '=', machine.id), ('role', '=', 'operator'), ('login_at', '<', window[1]),
            '|', ('logout_at', '=', False), ('logout_at', '>', window[0])])
        overlap = {}
        for entry in entries:
            seconds = (min(entry.logout_at or window[1], window[1]) - max(entry.login_at, window[0])).total_seconds()
            overlap[entry.employee_id] = overlap.get(entry.employee_id, 0.0) + max(0.0, seconds)
        length = max((window[1] - window[0]).total_seconds(), 1.0)
        people = sorted((item for item in overlap.items() if item[1] >= length * 0.2), key=lambda item: -item[1])
        return ['[E%s]' % employee.id for employee, _seconds in people[:2]]

    @api.model
    def _run_hours_after(self, docs, moment):
        now = fields.Datetime.now()
        seconds = 0.0
        for row in self.env['mes.performance.running'].sudo().search_read(
                [('performance_id', 'in', [doc.id for doc in docs])], ['start_time', 'end_time']):
            start = max(row['start_time'], moment) if row['start_time'] else moment
            end = min(row['end_time'] or now, now)
            seconds += max(0.0, (end - start).total_seconds())
        return seconds / 3600.0

    @api.model
    def _change_details(self, machine, kind, subject_id, recent_docs, windows, facts, operators):
        shifts = []
        for doc in recent_docs:
            fact = facts[doc.id]
            hours = fact['runtime'] / 3600.0
            if hours < 0.25:
                continue
            if kind == 'stop':
                amount = fact['stops'].get(subject_id, (0, 0.0))[0]
            elif kind == 'waste':
                amount = fact['waste'].get(subject_id, 0.0)
            elif fact['unaccounted'] is not None:
                amount = fact['unaccounted']
            else:
                continue
            entry = {'shift': self._shift_label(doc, windows[doc.id]), 'run_hours': round(hours, 1),
                     'rate': round(amount / hours, 2), '_amount': amount}
            if operators:
                entry['operators'] = self._shift_operators(machine, windows[doc.id])
            shifts.append(entry)
        details = {'by_shift': [{key: value for key, value in entry.items() if not key.startswith('_')}
                                for entry in shifts[-MAX_SHIFTS:]]}
        total = sum(entry['_amount'] for entry in shifts)
        busy = [entry for entry in shifts if entry['run_hours'] >= 1.0]
        if total and len(busy) >= 2:
            main = max(busy, key=lambda entry: entry['_amount'])
            if main['_amount'] >= total * MAIN_SHARE:
                details['mostly_in'] = main['shift']
        if kind == 'stop':
            last = self.env['mes.performance.alarm'].sudo().search(
                [('performance_id', 'in', [doc.id for doc in recent_docs]), ('loss_id', '=', subject_id)],
                order='start_time desc', limit=1)
            if last.start_time:
                tz = pytz.timezone((machine.company_id or self.env.company).tz or 'UTC')
                details['last_seen'] = pytz.utc.localize(last.start_time).astimezone(tz).strftime('%Y-%m-%d %H:%M')
                quiet = self._run_hours_after(recent_docs, last.start_time)
                details['run_hours_since_last'] = round(quiet, 1)
                details['status'] = 'stopped' if quiet >= QUIET_RUN_HOURS else 'still happening'
        elif len(busy) >= 2:
            peak = max(entry['rate'] for entry in busy)
            latest = busy[-1]['rate']
            if peak and latest <= peak * FADED_SHARE:
                details['status'] = 'faded in the latest shift'
            elif peak and latest >= peak * 0.7:
                details['status'] = 'still high in the latest shift'
        return details

    @api.model
    def _trend(self, machine, text, days, bucket):
        now = fields.Datetime.now()
        docs, windows, facts = self._closed_shift_facts(machine, now - timedelta(days=days), now)
        total = self._aggregate(docs, facts)
        subjects = []
        needle = (text or '').strip().lower()
        for event_id in total['stops']:
            name = self._subject_name('stop', event_id) or ''
            if needle in name.lower():
                subjects.append(('stop', event_id, name))
        for count_id in total['waste']:
            name = self._subject_name('waste', count_id) or ''
            if needle in name.lower():
                subjects.append(('waste', count_id, name))
        if needle in 'unaccounted loss':
            subjects.append(('unaccounted', 0, 'Unaccounted loss'))
        subjects.sort(key=lambda item: -(total['stops'].get(item[1], (0, 0.0))[0] if item[0] == 'stop'
                                         else total['waste'].get(item[1], 0.0)))
        groups = {}
        for doc in docs:
            label = fields.Date.to_string(doc.date) if bucket == 'day' else '%s %s' % (
                fields.Date.to_string(doc.date), doc.shift_id.name)
            groups.setdefault(label, []).append(doc)
        labels = list(groups)
        result = {'machine': machine.name, 'days': days, 'bucket': bucket, 'subjects': []}
        if not subjects:
            result['note'] = 'no stop reason or waste count on this machine matches the text in this period'
            return result
        first_day = docs[0].date if docs else now.date()
        for kind, subject_id, name in subjects[:MAX_SUBJECTS]:
            series = []
            for label in labels:
                rates = self._subject_rates(self._aggregate(groups[label], facts), kind, subject_id)
                if rates is None:
                    continue
                key = 'stops_per_hour' if kind == 'stop' else 'pieces_per_hour'
                series.append(dict({'period': label, 'run_hours': round(
                    sum(facts[doc.id]['runtime'] for doc in groups[label]) / 3600.0, 1)}, **rates,
                    _value=rates[key], _day=(groups[label][0].date - first_day).days))
            entry = {'subject': name, 'kind': kind,
                     'measure': 'stops_per_hour' if kind == 'stop' else 'pieces_per_hour'}
            values = [point['_value'] for point in series]
            if len(values) >= 2:
                half = len(values) // 2
                before_last = median(values[:-1])
                entry['stats'] = {
                    'last_period': series[-1]['period'],
                    'last_value': values[-1],
                    'median_before_last': round(before_last, 2),
                    'last_vs_before': direction(values[-1], before_last),
                    'first_half_median': round(median(values[:half]), 2),
                    'second_half_median': round(median(values[half:]), 2),
                    'overall_direction': direction(median(values[half:]), median(values[:half])),
                    'slope_per_day': round(slope([(point['_day'], point['_value']) for point in series]), 3),
                }
                lowest = min(range(len(values)), key=lambda index: values[index])
                entry['stats']['lowest_period'] = series[lowest]['period']
                entry['stats']['lowest_value'] = values[lowest]
                if lowest < len(values) - 1:
                    entry['stats']['since_lowest'] = direction(values[-1], values[lowest] or 0.0001)
            entry['series'] = [{key: value for key, value in point.items() if not key.startswith('_')}
                               for point in series]
            result['subjects'].append(entry)
        return result
