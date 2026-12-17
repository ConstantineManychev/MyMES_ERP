from psycopg2.extras import execute_values

from odoo import models, fields, api, _
from odoo.osv import expression
from datetime import datetime, time, timedelta
import pytz

from .mes_timeline import clip_segments, cut_timeline

LOGIN_ROLES = [
    ('operator', 'Operator'),
    ('supervisor', 'Supervisor'),
    ('technician', 'Technician'),
]
SLICE_FIELDS = (
    'user_id', 'machine_id', 'workcenter_id', 'period_name', 'performance_id', 'shift_id', 'shift_date',
    'employee_id', 'login_role', 'employee_department_id', 'employee_job_id', 'employee_parent_id',
    'product_id', 'product_tmpl_id', 'product_categ_id', 'row_shared_label', 'col_shared_label',
)
LABEL_FIELDS = {'row_group_label': 'row_shared_label', 'col_group_label': 'col_shared_label'}

class MesReportBaseWizard(models.TransientModel):
    _name = 'mes.report.base.wizard'
    _description = 'Base SKD Report Engine'

    row_by_stream = fields.Boolean("Stream (Rows)", default=False)
    col_by_stream = fields.Boolean("Stream (Columns)", default=False)
    row_by_part = fields.Boolean("Part (Rows)", default=False)
    col_by_part = fields.Boolean("Part (Columns)", default=False)
    row_by_piece = fields.Boolean("Piece (Rows)", default=False)
    col_by_piece = fields.Boolean("Piece (Columns)", default=False)

    start_datetime = fields.Datetime(string="Start Date & Time", required=True)
    end_datetime = fields.Datetime(string="End Date & Time", required=True)
    
    machine_filter_type = fields.Selection([
        ('in', 'In List'),
        ('not_in', 'Not in List')
    ], string="Machine Condition", default='in', required=True)
    machine_ids = fields.Many2many('mes.machine.settings', string="Machines")
    
    time_scale = fields.Selection([
        ('shift', 'By Shift (Date + Shift)'),
        ('day', 'By Logical Day'),
        ('month', 'By Month'),
        ('period', 'Entire Selected Period')
    ], string="Time Aggregation", default='shift', required=True)

    record_limit = fields.Integer(default=0)    

    limit_by = fields.Selection(
            selection='_get_limit_by_options',
            default='total_time',
            required=True
        )

    row_by_machine = fields.Boolean("Machine (Rows)", default=True)
    row_by_period = fields.Boolean("Period (Rows)", default=False)
    col_by_machine = fields.Boolean("Machine (Columns)", default=False)
    col_by_period = fields.Boolean("Period (Columns)", default=True)

    row_by_employee = fields.Boolean("Employee (Rows)", default=False,
                                     help="Who was logged in on the machine; nobody logged in shows as No operator.")
    col_by_employee = fields.Boolean("Employee (Columns)", default=False,
                                     help="Who was logged in on the machine; nobody logged in shows as No operator.")
    row_by_product = fields.Boolean("Product (Rows)", default=False)
    col_by_product = fields.Boolean("Product (Columns)", default=False)
    row_by_report = fields.Boolean("Shift Report (Rows)", default=False)
    col_by_report = fields.Boolean("Shift Report (Columns)", default=False)

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        tz_name = self.env.company.tz or self.env.user.tz or 'UTC'
        tz_obj = pytz.timezone(tz_name)
        
        now_loc = datetime.now(pytz.UTC).astimezone(tz_obj)
        today_loc = now_loc.date()

        shifts = self.env['mes.shift'].search([('company_id', '=', self.env.company.id)], order='start_hour asc')
        if shifts:
            m_shift = shifts[0]
            n_shift = shifts[-1]

            s_hr = int(m_shift.start_hour)
            s_min = int(round((m_shift.start_hour - s_hr) * 60))
            s_dt_loc = tz_obj.localize(datetime.combine(today_loc, time(s_hr, s_min)))
            res['start_datetime'] = s_dt_loc.astimezone(pytz.UTC).replace(tzinfo=None)

            e_hr = int(n_shift.end_hour)
            e_min = int(round((n_shift.end_hour - e_hr) * 60))
            e_dt_loc = tz_obj.localize(datetime.combine(today_loc, time(e_hr, e_min)))

            if n_shift.end_hour <= m_shift.start_hour:
                e_dt_loc += timedelta(days=1)
                
            res['end_datetime'] = e_dt_loc.astimezone(pytz.UTC).replace(tzinfo=None)
            
        return res

    @api.model
    def _get_limit_by_options(self):
        return [
            ('total_time', 'Total Time')
        ]
    
    def _get_filtered_machines(self):
        domain = []
        if self.machine_ids:
            operator = 'in' if self.machine_filter_type == 'in' else 'not in'
            domain.append(('id', operator, self.machine_ids.ids))
        return self.env['mes.machine.settings'].search(domain)

    def _is_item_allowed(self, item_id, filter_ids, filter_type):
        if not filter_ids:
            return True  
        if filter_type == 'in':
            return item_id in filter_ids
        else:
            return item_id not in filter_ids

    def _get_logical_periods(self, start_dt, end_dt, shifts, tz_name):
        tz_obj = pytz.timezone(tz_name)
        s_utc = pytz.UTC.localize(start_dt)
        e_utc = pytz.UTC.localize(end_dt)
        
        s_loc = s_utc.astimezone(tz_obj)
        e_loc = e_utc.astimezone(tz_obj)
        
        cur_date = s_loc.date()
        end_date = e_loc.date()
        
        periods = {}
        
        while cur_date <= end_date:
            for shift in shifts:
                s_hr = int(shift.start_hour)
                s_min = int(round((shift.start_hour - s_hr) * 60))
                shift_s = tz_obj.localize(datetime.combine(cur_date, time(s_hr, s_min)))
                
                e_hr = int(shift.end_hour)
                e_min = int(round((shift.end_hour - e_hr) * 60))
                shift_e = tz_obj.localize(datetime.combine(cur_date, time(e_hr, e_min)))
                
                if shift.end_hour <= shift.start_hour:
                    shift_e += timedelta(days=1)
                    
                if shift_s < e_utc and shift_e > s_utc:
                    act_s = max(shift_s, s_utc).astimezone(pytz.UTC).replace(tzinfo=None)
                    act_e = min(shift_e, e_utc).astimezone(pytz.UTC).replace(tzinfo=None)
                    
                    if self.time_scale == 'shift':
                        p_name = f"{shift_s.strftime('%Y-%m-%d %H:%M')} [{shift.name}]"
                    elif self.time_scale == 'day':
                        p_name = shift_s.strftime('%Y-%m-%d')
                    elif self.time_scale == 'month':
                        p_name = shift_s.strftime('%Y-%m')
                    else:
                        p_name = "All Period"
                        
                    if p_name not in periods:
                        periods[p_name] = []
                    periods[p_name].append((act_s, act_e))
                    
            cur_date += timedelta(days=1)
            
        return periods

    def _merge_intervals(self, intervals):
        if not intervals: return []
        intervals.sort(key=lambda x: x[0])
        merged = [intervals[0]]
        for current in intervals[1:]:
            last = merged[-1]
            if current[0] <= last[1]: merged[-1] = (last[0], max(last[1], current[1]))
            else: merged.append(current)
        return merged

    @staticmethod
    def _intersect(intervals, start, end):
        return [(max(s, start), min(e, end)) for s, e in intervals if s < end and e > start]

    @staticmethod
    def _uncovered(start, end, covered):
        gaps = []
        current = start
        for c_start, c_end in sorted(covered):
            if c_start > current:
                gaps.append((current, min(c_start, end)))
            current = max(current, c_end)
            if current >= end:
                break
        if current < end:
            gaps.append((current, end))
        return [(s, e) for s, e in gaps if s < e]

    def _working_intervals(self, machine, workcenter, blocks):
        intervals = []
        for block_start, block_end in blocks:
            active, _planned = machine._get_planned_working_intervals(block_start, block_end, workcenter)
            intervals.extend(tuple(interval) for interval in active)
        return self._merge_intervals(intervals)

    @staticmethod
    def _local_window(tz, start_utc, end_utc):
        fmt = '%Y-%m-%d %H:%M:%S.%f'
        return (pytz.utc.localize(start_utc).astimezone(tz).strftime(fmt),
                pytz.utc.localize(end_utc).astimezone(tz).strftime(fmt))

    def _fetch_window_counts(self, windows, tags):
        if not windows or not tags:
            return []
        grouped = {}
        for key, m_name, s_str, e_str in windows:
            grouped.setdefault((key, m_name), []).append((s_str, e_str))
        keys = list(grouped)
        tokens, machines, starts, ends = [], [], [], []
        for index, group in enumerate(keys):
            for s_str, e_str in self._merge_intervals(grouped[group]):
                tokens.append(str(index))
                machines.append(group[1])
                starts.append(s_str)
                ends.append(e_str)
        with self.env['mes.timescale.base']._connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT g.token, g.m_name, t.tag_name,
                           SUM(t.sum_val), SUM(t.cum_val)
                    FROM unnest(%s::varchar[], %s::varchar[],
                                %s::timestamp[], %s::timestamp[])
                         AS g(token, m_name, start_t, end_t)
                    JOIN LATERAL (
                        SELECT agg.tag_name,
                               agg.sum_val,
                               agg.max_val - CASE
                                   WHEN prev.value <= agg.min_val THEN prev.value
                                   ELSE agg.min_val
                               END AS cum_val
                        FROM (
                            SELECT tc.tag_name,
                                   COALESCE(SUM(tc.value), 0) AS sum_val,
                                   COALESCE(MAX(tc.value), 0) AS max_val,
                                   COALESCE(MIN(tc.value), 0) AS min_val
                            FROM telemetry_count tc
                            WHERE tc.machine_name = g.m_name
                              AND tc.tag_name = ANY(%s::varchar[])
                              AND tc.time > g.start_t AND tc.time <= g.end_t
                              AND tc.time > %s::timestamp AND tc.time <= %s::timestamp
                            GROUP BY tc.tag_name
                        ) agg
                        LEFT JOIN LATERAL (
                            SELECT p.value
                            FROM telemetry_count p
                            WHERE p.machine_name = g.m_name
                              AND p.tag_name = agg.tag_name
                              AND p.time <= g.start_t
                            ORDER BY p.time DESC
                            LIMIT 1
                        ) prev ON TRUE
                    ) t ON TRUE
                    GROUP BY g.token, g.m_name, t.tag_name
                """, (tokens, machines, starts, ends, list(tags), min(starts), max(ends)))
                return [(keys[int(token)][0], m_name, tag_name, sum_val, cum_val)
                        for token, m_name, tag_name, sum_val, cum_val in cur.fetchall()]

    def _report_docs(self, workcenter, start, end):
        docs = self.env['mes.machine.performance'].search([
            ('machine_id', '=', workcenter.id),
            ('date', '>=', (start - timedelta(days=2)).date()),
            ('date', '<=', (end + timedelta(days=2)).date()),
        ])
        return docs, {doc.id: doc._shift_window_utc() for doc in docs}

    def _report_segments(self, workcenter, start, end, doc_windows):
        doc_layer = [(doc_start, doc_end, doc_id) for doc_id, (doc_start, doc_end) in doc_windows.items()]
        return cut_timeline(start, end, [workcenter._login_spans(start, end),
                                         workcenter._product_spans(start, end), doc_layer])

    @staticmethod
    def _slice_key(values):
        login, product_id, doc_id = values
        _entry_id, employee_id, role = login or (None, None, None)
        return (doc_id or None, employee_id or None, role or None, product_id or None)

    def _slice_pieces(self, segments, working):
        return clip_segments(segments, working, self._slice_key)

    def _running_intervals(self, workcenter, start, end):
        now = fields.Datetime.now()
        rows = self.env['mes.performance.running'].sudo().search_read([
            ('performance_id.machine_id', '=', workcenter.id),
            ('start_time', '<', end),
            '|', ('end_time', '=', False), ('end_time', '>', start),
        ], ['start_time', 'end_time'], order='start_time')
        return [(row['start_time'], row['end_time'] or now) for row in rows if row['start_time']]

    def _slice_names(self, keys):
        doc_ids = list({doc_id for doc_id, _employee, _role, _product in keys if doc_id})
        employee_ids = list({employee_id for _doc, employee_id, _role, _product in keys if employee_id})
        product_ids = list({product_id for _doc, _employee, _role, product_id in keys if product_id})
        docs = self.env['mes.machine.performance'].sudo().browse(doc_ids)
        employees = self.env['hr.employee'].sudo().with_context(active_test=False).browse(employee_ids)
        products = self.env['product.product'].sudo().with_context(active_test=False).browse(product_ids)
        return {
            'report': {doc.id: doc for doc in docs},
            'employee': {employee.id: employee.name for employee in employees},
            'product': {product.id: product.display_name for product in products},
        }

    def _slice_values(self, machine, workcenter, p_name, key, names):
        doc_id, employee_id, role, product_id = key
        doc = names['report'].get(doc_id)
        return {
            'user_id': self.env.user.id,
            'machine_id': machine.id,
            'workcenter_id': workcenter.id,
            'period_name': p_name,
            'performance_id': doc_id or False,
            'shift_id': doc.shift_id.id if doc else False,
            'shift_date': doc.date if doc else False,
            'employee_id': employee_id or False,
            'login_role': role or False,
            'product_id': product_id or False,
        }

    def _slice_label_parts(self, machine_name, key, names, axis):
        prefix = 'row' if axis == 'row' else 'col'
        doc_id, employee_id, _role, product_id = key
        parts = []
        if getattr(self, f'{prefix}_by_machine'):
            parts.append(machine_name)
        if getattr(self, f'{prefix}_by_report'):
            doc = names['report'].get(doc_id)
            parts.append(doc.name if doc else _('No shift report'))
        if getattr(self, f'{prefix}_by_employee'):
            parts.append(names['employee'].get(employee_id, '') if employee_id else _('No operator'))
        if getattr(self, f'{prefix}_by_product'):
            parts.append(names['product'].get(product_id, '') if product_id else _('No product'))
        return parts

    def _join_label(self, parts, p_name, axis):
        prefix = 'row' if axis == 'row' else 'col'
        parts = list(parts) + ([p_name] if getattr(self, f'{prefix}_by_period') else [])
        return " | ".join(parts) if parts else "All Data"

    def _shared_labels(self, machine_name, p_name, key, names):
        return {
            'row_shared_label': self._join_label(
                self._slice_label_parts(machine_name, key, names, 'row'), p_name, 'row'),
            'col_shared_label': self._join_label(
                self._slice_label_parts(machine_name, key, names, 'col'), p_name, 'col'),
        }

    def _limit_score(self, sums, run_hours):
        return 0.0

    def _limit_fact_rows(self, fact_rows, runtime_rows, sum_fields):
        if self.record_limit <= 0:
            return fact_rows
        hours = {}
        for row in runtime_rows:
            pair = (row['row_shared_label'], row['col_shared_label'])
            hours[pair] = hours.get(pair, 0.0) + row['run_hours']
        totals = {}
        for row in fact_rows:
            pair = (row['row_group_label'], row['col_group_label'])
            entry = totals.setdefault(pair, {'shared': (row['row_shared_label'], row['col_shared_label']),
                                             **{name: 0.0 for name in sum_fields}})
            for name in sum_fields:
                entry[name] += row[name]
        ranked = sorted(totals, key=lambda pair: self._limit_score(totals[pair], hours.get(totals[pair]['shared'], 0.0)),
                        reverse=True)
        kept = set(ranked[:self.record_limit])
        return [row for row in fact_rows if (row['row_group_label'], row['col_group_label']) in kept]

    def _structure_labels(self, record):
        return {
            'stream': record.stream_id.name if record and record.stream_id else _('No stream'),
            'part': record.part_id.name if record and record.part_id else _('No part'),
            'piece': record.piece_id.name if record and record.piece_id else _('No piece'),
        }

    def _structure_label_parts(self, labels, axis):
        prefix = 'row' if axis == 'row' else 'col'
        parts = []
        if getattr(self, f'{prefix}_by_stream'):
            parts.append(labels['stream'])
        if getattr(self, f'{prefix}_by_part'):
            parts.append(labels['part'])
        if getattr(self, f'{prefix}_by_piece'):
            parts.append(labels['piece'])
        return parts

    def _build_skd_context(self, measures):
        return {
            'pivot_row_groupby': ['row_group_label'],
            'pivot_column_groupby': ['col_group_label'],
            'graph_groupbys': ['period_name', 'row_group_label'],
            'graph_measure': measures[0] if measures else 'frequency',
            'pivot_measures': measures,
        }

    def action_generate_report(self):
        pass


class MesReportLineMixin(models.AbstractModel):
    _name = 'mes.report.line.mixin'
    _description = 'Report Line Dimensions'
    _sum_fields = ()
    _rate_fields = ()

    user_id = fields.Many2one('res.users', string="User", index=True)
    row_kind = fields.Selection([
        ('fact', 'Fact'),
        ('runtime', 'Run Time'),
    ], string="Row Kind", required=True, default='fact', index=True)
    machine_id = fields.Many2one('mes.machine.settings', string="Machine")
    workcenter_id = fields.Many2one('mrp.workcenter', string="Work Center")
    period_name = fields.Char(string="Period")
    performance_id = fields.Many2one('mes.machine.performance', string="Shift Report")
    shift_id = fields.Many2one('mes.shift', string="Shift")
    shift_date = fields.Date(string="Shift Date")
    employee_id = fields.Many2one('hr.employee', string="Employee",
                                  help="Who was logged in on the machine; empty when nobody was.")
    login_role = fields.Selection(LOGIN_ROLES, string="Login Role")
    employee_department_id = fields.Many2one(related='employee_id.department_id', store=True,
                                             string="Department")
    employee_job_id = fields.Many2one(related='employee_id.job_id', store=True, string="Job Position")
    employee_parent_id = fields.Many2one(related='employee_id.parent_id', store=True, string="Manager")
    product_id = fields.Many2one('product.product', string="Product")
    product_tmpl_id = fields.Many2one(related='product_id.product_tmpl_id', store=True,
                                      string="Product Template")
    product_categ_id = fields.Many2one(related='product_id.categ_id', store=True, string="Product Category")
    row_group_label = fields.Char(string="Rows Level")
    col_group_label = fields.Char(string="Columns Level")
    row_shared_label = fields.Char(string="Rows Level Without Facts")
    col_shared_label = fields.Char(string="Columns Level Without Facts")
    run_hours = fields.Float(string="Run Hours", digits=(16, 2),
                             help="Running time of the machines, shifts, people and products in the cell.")

    @api.model
    def _fill_related_values(self, rows):
        for name, field in self._fields.items():
            if not (field.related and field.store):
                continue
            path = field.related.split('.') if isinstance(field.related, str) else list(field.related)
            if len(path) != 2:
                continue
            source, attribute = path
            source_ids = list({row[source] for row in rows if row.get(source)})
            records = self.env[self._fields[source].comodel_name].sudo().with_context(
                active_test=False).browse(source_ids)
            values = {}
            for record in records:
                value = record[attribute]
                values[record.id] = value.id if isinstance(value, models.BaseModel) else value
            for row in rows:
                row[name] = values.get(row.get(source)) if row.get(source) else False

    @api.model
    def _insert_rows(self, rows):
        if not rows:
            return
        self._fill_related_values(rows)
        columns = sorted({name for row in rows for name in row})
        kinds = {name: self._fields[name].type for name in columns}
        now = fields.Datetime.now()
        uid = self.env.uid

        def cell(row, name):
            value = row.get(name, False)
            return None if value is False and kinds[name] != 'boolean' else value

        values = [tuple(cell(row, name) for name in columns) + (uid, now, uid, now) for row in rows]
        names = ', '.join(f'"{name}"' for name in columns + ['create_uid', 'create_date', 'write_uid', 'write_date'])
        self.flush_model()
        execute_values(self.env.cr._obj, f'INSERT INTO "{self._table}" ({names}) VALUES %s', values, page_size=2000)
        self.invalidate_model()

    @api.model
    def fields_get(self, allfields=None, attributes=None):
        result = super().fields_get(allfields=allfields, attributes=attributes)
        hidden = self._rate_fields + ('run_hours', 'row_kind', 'row_shared_label', 'col_shared_label')
        for name in hidden:
            if name in result:
                result[name]['groupable'] = False
        for name in ('row_kind', 'row_shared_label', 'col_shared_label'):
            if name in result:
                result[name]['searchable'] = False
        return result

    @api.model
    def _shared_label_values(self, label_field, operator, value):
        groups = self._read_group([
            ('user_id', '=', self.env.uid),
            ('row_kind', '=', 'fact'),
            (label_field, operator, value),
        ], groupby=[LABEL_FIELDS[label_field]])
        return [shared for (shared,) in groups]

    @staticmethod
    def _is_leaf(term):
        return isinstance(term, (list, tuple)) and len(term) == 3

    @staticmethod
    def _leaf_field(term):
        return str(term[0]).split('.')[0]

    @api.model
    def _runtime_leaf(self, term):
        field = self._leaf_field(term)
        if field in LABEL_FIELDS:
            name, operator, value = term
            return (LABEL_FIELDS[field], 'in', self._shared_label_values(field, operator, value))
        if field in SLICE_FIELDS:
            return tuple(term)
        return None

    @api.model
    def _runtime_domain(self, domain):
        terms = expression.normalize_domain(domain)
        translated = []
        index = 0
        while index < len(terms):
            term = terms[index]
            if term == '!' and index + 1 < len(terms) and self._is_leaf(terms[index + 1]) \
                    and self._runtime_leaf(terms[index + 1]) is None:
                translated.append(expression.TRUE_LEAF)
                index += 2
                continue
            if self._is_leaf(term):
                leaf = self._runtime_leaf(term)
                translated.append(leaf if leaf is not None else expression.TRUE_LEAF)
            else:
                translated.append(term)
            index += 1
        return expression.AND([translated, [('row_kind', '=', 'runtime')]])

    @api.model
    def _cell_measures(self, sums, run_hours):
        return {'run_hours': run_hours}

    @api.model
    def read_group(self, domain, fields, groupby, offset=0, limit=None, orderby=False, lazy=True):
        result = super().read_group(domain, fields, groupby, offset=offset, limit=limit,
                                    orderby=orderby, lazy=lazy)
        requested = {spec.split(':')[0] for spec in fields}
        if not requested & set(self._rate_fields + ('run_hours',)):
            return result
        for row in result:
            cell = row.get('__domain', domain)
            facts = super().read_group(expression.AND([cell, [('row_kind', '=', 'fact')]]),
                                       [f'{name}:sum' for name in self._sum_fields], [], lazy=False)
            sums = {name: (facts[0].get(name) or 0.0) if facts else 0.0 for name in self._sum_fields}
            runtime = super().read_group(self._runtime_domain(cell), ['run_hours:sum'], [], lazy=False)
            run_hours = (runtime[0].get('run_hours') or 0.0) if runtime else 0.0
            row.update({name: value for name, value in self._cell_measures(sums, run_hours).items()
                        if name in requested})
        return result
