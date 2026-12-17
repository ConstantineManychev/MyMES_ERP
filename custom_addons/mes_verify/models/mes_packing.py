from datetime import timedelta

import pytz

from odoo import _, api, fields, models

from .mes_defect import SEVERITIES

NO_GROUP = 'none'
TREND_RANGES = {
    'shift': None,
    '24h': (timedelta(hours=24), 'hour'),
    '7d': (timedelta(days=7), 'day'),
    '30d': (timedelta(days=30), 'day'),
}


def ideal_per_second(workcenter):
    return workcenter.ideal_capacity_per_min / 60.0 if workcenter.ideal_capacity_per_min > 0 else 1.0


def merge_windows(windows):
    merged = []
    for start, end in sorted(window for window in windows if window[1] > window[0]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


class MesPacking(models.AbstractModel):
    _name = 'mes.packing'
    _description = 'Packing Figures From VerifySystem'

    @api.model
    def _window_arrays(self, windows):
        keys, workcenters, starts, ends = [], [], [], []
        for index, (key, workcenter_id, start, end) in enumerate(windows):
            keys.append(index)
            workcenters.append(workcenter_id)
            starts.append(start)
            ends.append(end)
        return keys, workcenters, starts, ends

    @api.model
    def _packed(self, windows):
        result = {}
        if not windows:
            return result
        self.env['mes.production.outer'].flush_model()
        self.env['mes.production.report'].flush_model()
        indexes, workcenters, starts, ends = self._window_arrays(windows)
        self.env.cr.execute("""
            SELECT w.idx, COUNT(o.id), COALESCE(SUM(r.cones_per_outer), 0),
                   COUNT(o.id) FILTER (WHERE COALESCE(r.cones_per_outer, 0) = 0)
              FROM unnest(%s::int[], %s::int[], %s::timestamp[], %s::timestamp[]) AS w(idx, wc, ws, we)
              JOIN mes_production_report r ON r.machine_id = w.wc AND r.verify_line_id IS NOT NULL
              JOIN mes_production_outer o ON o.report_id = r.id
                   AND o.scanned_at >= w.ws AND o.scanned_at < w.we AND o.verify_missing IS NOT TRUE
             GROUP BY w.idx
        """, (indexes, workcenters, starts, ends))
        for index, outers, cones, unsized in self.env.cr.fetchall():
            entry = result.setdefault(windows[index][0], {'outers': 0, 'cones': 0.0, 'unsized': 0})
            entry['outers'] += outers
            entry['cones'] += float(cones)
            entry['unsized'] += unsized
        return result

    @api.model
    def _defect_rows(self, windows):
        if not windows:
            return []
        for model in ('mes.production.qc.defect', 'mes.production.qc', 'mes.production.report'):
            self.env[model].flush_model()
        indexes, workcenters, starts, ends = self._window_arrays(windows)
        self.env.cr.execute("""
            SELECT w.idx, q.check_time, l.defect_id, l.verify_code, COALESCE(l.rejected, 0), COALESCE(l.found, 0)
              FROM unnest(%s::int[], %s::int[], %s::timestamp[], %s::timestamp[]) AS w(idx, wc, ws, we)
              JOIN mes_production_report r ON r.machine_id = w.wc AND r.verify_line_id IS NOT NULL
              JOIN mes_production_qc q ON q.report_id = r.id AND q.check_time >= w.ws AND q.check_time < w.we
              JOIN mes_production_qc_defect l ON l.qc_id = q.id
        """, (indexes, workcenters, starts, ends))
        rows = self.env.cr.fetchall()
        defects = self.env['mes.defect'].sudo().browse({row[2] for row in rows if row[2]})
        names = {defect.id: (defect.name, defect.severity or NO_GROUP) for defect in defects}
        return [{
            'key': windows[index][0],
            'moment': moment,
            'defect': f'd{defect_id}' if defect_id else f'c{code}',
            'name': names[defect_id][0] if defect_id else code,
            'severity': names[defect_id][1] if defect_id else NO_GROUP,
            'in_catalog': bool(defect_id),
            'rejected': rejected,
            'found': found,
        } for index, moment, defect_id, code, rejected, found in rows]

    @api.model
    def _defect_totals(self, rows):
        totals = {}
        for row in rows:
            entry = totals.setdefault(row['defect'], {
                'defect': row['defect'], 'name': row['name'], 'severity': row['severity'],
                'in_catalog': row['in_catalog'], 'rejected': 0, 'found': 0})
            entry['rejected'] += row['rejected']
            entry['found'] += row['found']
        return sorted(totals.values(), key=lambda entry: (-entry['rejected'], entry['name']))

    @api.model
    def _figures(self, workcenter, produced, packed, plan_sec):
        waste = produced - packed['cones'] if produced else 0.0
        ideal = plan_sec * ideal_per_second(workcenter)
        return {
            'packed': packed['cones'],
            'packed_outers': packed['outers'],
            'unsized': packed['unsized'],
            'waste': waste,
            'waste_pct': waste / produced * 100.0 if produced else 0.0,
            'packed_oee': packed['cones'] / ideal * 100.0 if ideal > 0 else 0.0,
            'ideal': ideal,
        }

    @api.model
    def _severity_labels(self):
        return dict(SEVERITIES, **{NO_GROUP: _("No Group")})

    @api.model
    def _top_defect(self, rows):
        totals = [entry for entry in self._defect_totals(rows) if entry['rejected'] > 0]
        return f"{totals[0]['name']} ({round(totals[0]['rejected'])})" if totals else False

    @api.model
    def _defect_comparison(self, workcenter, windows_by_shift):
        labels = self._severity_labels()
        entries = {}
        for side, (windows, hours) in windows_by_shift.items():
            for entry in self._defect_totals(self._defect_rows(windows)):
                row = entries.setdefault(entry['defect'], {
                    'key': entry['defect'],
                    'name': entry['name'],
                    'severity_label': labels.get(entry['severity'], ''),
                    'previous': {'rejected': 0.0, 'per_hour': 0.0},
                    'current': {'rejected': 0.0, 'per_hour': 0.0},
                })
                row[side]['rejected'] = entry['rejected']
                row[side]['per_hour'] = round(entry['rejected'] / hours, 1) if hours > 0 else 0.0
        return sorted(entries.values(), key=lambda row: (-row['current']['rejected'], -row['previous']['rejected'],
                                                         row['name']))

    @api.model
    def _chart_series(self, workcenter, start_local, start_utc, end_utc, bucket_minutes, size):
        zone = pytz.timezone(workcenter.company_id.tz or 'UTC')
        bucket_sec = max(1, bucket_minutes) * 60
        rows = self._defect_rows([(0, workcenter.id, start_utc, end_utc)])

        def position(moment):
            local = pytz.utc.localize(moment).astimezone(zone).replace(tzinfo=None)
            offset = (local - start_local).total_seconds()
            index = int(offset // bucket_sec) + 1 if offset >= 0 else None
            return index if index is not None and index < size else None

        total = [0.0] * size
        groups = {}
        defects = {}
        labels = self._severity_labels()
        for row in rows:
            index = position(row['moment'])
            if index is None or not row['rejected']:
                continue
            total[index] += row['rejected']
            group = groups.setdefault(row['severity'], [0.0] * size)
            group[index] += row['rejected']
            defect = defects.setdefault(row['defect'], {'key': row['defect'], 'name': row['name'],
                                                         'severity': row['severity'], 'rejected': 0.0,
                                                         'data': [0.0] * size})
            defect['data'][index] += row['rejected']
            defect['rejected'] += row['rejected']
        packed = [0.0] * size
        self.env['mes.production.outer'].flush_model()
        self.env['mes.production.report'].flush_model()
        self.env.cr.execute("""
            SELECT o.scanned_at, COALESCE(r.cones_per_outer, 0)
              FROM mes_production_report r
              JOIN mes_production_outer o ON o.report_id = r.id
             WHERE r.machine_id = %s AND r.verify_line_id IS NOT NULL
               AND o.scanned_at >= %s AND o.scanned_at < %s AND o.verify_missing IS NOT TRUE
        """, (workcenter.id, start_utc, end_utc))
        for moment, cones in self.env.cr.fetchall():
            index = position(moment)
            if index is not None:
                packed[index] += float(cones)
        order = [code for code, _label in SEVERITIES] + [NO_GROUP]
        return {
            'packed': packed,
            'packed_total': sum(packed),
            'total': total,
            'rejected': sum(total),
            'groups': [{'key': code, 'name': labels[code], 'data': groups[code]} for code in order if code in groups],
            'defects': sorted(defects.values(), key=lambda entry: (-entry['rejected'], entry['name'])),
        }

    @api.model
    def _trend(self, workcenter, range_key, mode, defect_key):
        zone = pytz.timezone(workcenter.company_id.tz or 'UTC')
        now = fields.Datetime.now()
        if range_key == 'shift' or range_key not in TREND_RANGES:
            start_local, end_local = self.env['mes.shift'].get_current_shift_window(workcenter)
            if not start_local:
                start_local = pytz.utc.localize(now).astimezone(zone).replace(tzinfo=None) - timedelta(hours=8)
            start = zone.localize(start_local, is_dst=False).astimezone(pytz.utc).replace(tzinfo=None)
            step = 'hour'
            range_key = 'shift'
        else:
            span, step = TREND_RANGES[range_key]
            start = now - span
        rows = self._defect_rows([(0, workcenter.id, start, now)])
        defects = self._defect_totals(rows)

        def bucket(moment):
            local = pytz.utc.localize(moment).astimezone(zone).replace(tzinfo=None)
            return local.replace(minute=0, second=0) if step == 'hour' else local.replace(hour=0, minute=0, second=0)

        first = bucket(start)
        last = bucket(now)
        labels = []
        cursor = first
        while cursor <= last:
            labels.append(cursor)
            cursor += timedelta(hours=1) if step == 'hour' else timedelta(days=1)
        position = {label: index for index, label in enumerate(labels)}
        severity_labels = self._severity_labels()
        series = {}
        if mode == 'group':
            order = [code for code, _label in SEVERITIES] + [NO_GROUP]
            for code in order:
                series[code] = {'key': code, 'name': severity_labels[code], 'data': [0] * len(labels)}
            selector = lambda row: row['severity']
        elif mode == 'defect':
            chosen = defect_key or (defects[0]['defect'] if defects else '')
            name = next((entry['name'] for entry in defects if entry['defect'] == chosen), chosen)
            series[chosen] = {'key': chosen, 'name': name, 'data': [0] * len(labels)}
            selector = lambda row: row['defect']
            defect_key = chosen
        else:
            series['total'] = {'key': 'total', 'name': _("Rejected"), 'data': [0] * len(labels)}
            selector = lambda row: 'total'
        for row in rows:
            target = series.get(selector(row))
            index = position.get(bucket(row['moment']))
            if target is not None and index is not None:
                target['data'][index] += row['rejected']
        fmt = '%H:%M' if step == 'hour' else '%d/%m'
        return {
            'ok': True,
            'machine': workcenter.name,
            'range': range_key,
            'mode': mode,
            'defect': defect_key or '',
            'labels': [label.strftime(fmt) for label in labels],
            'series': [entry for entry in series.values() if mode != 'group' or any(entry['data'])],
            'defects': [{'key': entry['defect'], 'name': entry['name'], 'rejected': entry['rejected']}
                        for entry in defects],
            'total': sum(row['rejected'] for row in rows),
        }
