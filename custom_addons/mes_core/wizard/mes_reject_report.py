from odoo import models, fields, api
import pytz

from ..models.mes_timeline import seconds_by_key

class MesRejectReportWizard(models.TransientModel):
    _name = 'mes.reject.report.wizard'
    _inherit = 'mes.report.base.wizard'
    _description = 'Reject Report Matrix Wizard'

    cnt_filter_type = fields.Selection([('in', 'In List'), ('not_in', 'Not in List')], string="Count Condition", default='in', required=True)
    cnt_ids = fields.Many2many('mes.counts', string="Reject Counts")

    row_by_cnt = fields.Selection([('none', 'None'), ('flat', 'Element Only'), ('hierarchy', 'Hierarchy Only'), ('full', 'Hierarchy + Element')], string="Count (Rows)", default='flat', required=True)
    row_by_is_mod = fields.Boolean("Is Module (Rows)", default=False)
    row_by_wheel = fields.Boolean("Wheel Number (Rows)", default=False)
    row_by_mod = fields.Boolean("Module Number (Rows)", default=False)

    col_by_cnt = fields.Selection([('none', 'None'), ('flat', 'Element Only'), ('hierarchy', 'Hierarchy Only'), ('full', 'Hierarchy + Element')], string="Count (Columns)", default='none', required=True)
    col_by_is_mod = fields.Boolean("Is Module (Columns)", default=False)
    col_by_wheel = fields.Boolean("Wheel Number (Columns)", default=False)
    col_by_mod = fields.Boolean("Module Number (Columns)", default=False)

    show_qty = fields.Boolean("Total Quantity (pcs)", default=True)
    show_qty_per_hour = fields.Boolean("Qty per Hour (pcs/h)", default=True)

    limit_by = fields.Selection(selection='_get_limit_by_options', default='qty', required=True)

    @api.model
    def _get_limit_by_options(self):
        return [('qty', 'Quantity'), ('qty_per_hour', 'Qty per Hour')]

    def _resolve_path(self, path_str):
        if not path_str: return []
        ids = [int(x) for x in str(path_str).strip('/').split('/') if x]
        recs = self.env['mes.counts'].browse(ids)
        id_map = {rec.id: rec.name for rec in recs}
        return [id_map.get(i, str(i)) for i in ids]

    def _docs_with_login_counts(self, doc_ids):
        if not doc_ids:
            return set()
        self.env['mes.performance.login.count'].flush_model(['performance_id'])
        self.env.cr.execute(
            "SELECT DISTINCT performance_id FROM mes_performance_login_count WHERE performance_id IN %s",
            (tuple(doc_ids),))
        return {row[0] for row in self.env.cr.fetchall()}

    def _limit_score(self, sums, run_hours):
        if self.limit_by == 'qty_per_hour':
            return sums['qty'] / run_hours if run_hours > 0 else 0.0
        return sums['qty']

    def _count_label(self, head, count, hierarchy, p_name, axis):
        prefix = 'row' if axis == 'row' else 'col'
        by_cnt = getattr(self, f'{prefix}_by_cnt')
        parts = list(head) + self._structure_label_parts(self._structure_labels(count), axis)
        if by_cnt == 'hierarchy':
            parts.append(" / ".join(hierarchy[:-1]) if len(hierarchy) > 1 else hierarchy[0])
        elif by_cnt == 'flat':
            parts.append(hierarchy[-1])
        elif by_cnt == 'full':
            parts.append(" / ".join(hierarchy))
        if getattr(self, f'{prefix}_by_period'):
            parts.append(p_name)
        if getattr(self, f'{prefix}_by_is_mod'):
            parts.append("Mod" if count.is_module_count else "Non-Mod")
        if getattr(self, f'{prefix}_by_wheel'):
            parts.append(f"W: {count.wheel or '0'}")
        if getattr(self, f'{prefix}_by_mod'):
            parts.append(f"M: {count.module or '0'}")
        return " | ".join(parts) if parts else "All Data"

    def _collect_machine(self, machine, workcenter, now_utc, runtimes, live_windows, line_docs):
        mac_tz = pytz.timezone(workcenter.company_id.tz or 'UTC')
        shifts = self.env['mes.shift'].search([('company_id', '=', workcenter.company_id.id)], order='start_hour asc')
        periods_dict = self._get_logical_periods(self.start_datetime, self.end_datetime, shifts,
                                                 workcenter.company_id.tz or 'UTC')
        blocks = [block for time_blocks in periods_dict.values() for block in time_blocks]
        if not blocks:
            return
        range_start = min(block[0] for block in blocks)
        range_end = min(max(block[1] for block in blocks), now_utc)
        if range_start >= range_end:
            return

        docs, doc_windows = self._report_docs(workcenter, range_start, range_end)
        filled = self._docs_with_login_counts([doc.id for doc in docs if doc.state == 'done'])
        segments = self._report_segments(workcenter, range_start, range_end, doc_windows)
        running = self._running_intervals(workcenter, range_start, range_end)

        for p_name, time_blocks in periods_dict.items():
            if not time_blocks:
                continue
            p_start = min(t[0] for t in time_blocks)
            p_end = min(max(t[1] for t in time_blocks), now_utc)
            if p_start >= p_end:
                continue
            working = self._working_intervals(machine, workcenter, time_blocks)
            pieces = self._slice_pieces(segments, working)
            for key, seconds in seconds_by_key(running, pieces).items():
                slice_id = (machine.id, p_name, key)
                runtimes[slice_id] = runtimes.get(slice_id, 0.0) + seconds / 3600.0
            inside = {doc_id for doc_id, (doc_start, doc_end) in doc_windows.items()
                      if doc_id in filled and doc_start >= p_start and doc_end <= p_end}
            for doc_id in inside:
                line_docs[doc_id] = (machine.id, p_name)
            for piece_start, piece_end, key in pieces:
                if key[0] not in inside:
                    live_windows.append(((machine.id, p_name, key), machine.name)
                                        + self._local_window(mac_tz, piece_start, piece_end))

    def _add_line_counts(self, facts, line_docs, cnt_ids_tuple):
        if not line_docs:
            return
        self.env['mes.performance.login.count'].flush_model()
        self.env.cr.execute("""
            SELECT performance_id, count_id, employee_id, role, product_id, SUM(qty)
            FROM mes_performance_login_count
            WHERE performance_id IN %s AND count_id IN %s
            GROUP BY performance_id, count_id, employee_id, role, product_id
        """, (tuple(line_docs), cnt_ids_tuple))
        for doc_id, count_id, employee_id, role, product_id, qty in self.env.cr.fetchall():
            m_id, p_name = line_docs[doc_id]
            key = (doc_id, employee_id or None, role or None, product_id or None)
            fact_id = (m_id, p_name, key, count_id)
            facts[fact_id] = facts.get(fact_id, 0.0) + qty

    def action_generate_report(self):
        Line = self.env['mes.reject.report.line']
        Line.search([('user_id', '=', self.env.user.id)]).unlink()
        machines = self._get_filtered_machines()
        if not machines: return

        now_utc = fields.Datetime.now()
        valid_tags = []
        cnt_ids_list = []
        sig_map = {}
        for m in machines:
            signals = m.count_tag_ids
            if self.cnt_ids:
                signals = signals.filtered(lambda s: s.count_id in self.cnt_ids) if self.cnt_filter_type == 'in' else signals.filtered(lambda s: s.count_id not in self.cnt_ids)
            for s in signals:
                if s.count_id:
                    valid_tags.append(s.tag_name)
                    cnt_ids_list.append(s.count_id.id)
                    sig_map[(m.name, s.tag_name)] = {'cnt': s.count_id, 'is_cum': s.is_cumulative}

        valid_tags = list(set(valid_tags))
        cnt_ids_tuple = tuple(set(cnt_ids_list))
        if not cnt_ids_tuple: return

        runtimes = {}
        live_windows = []
        line_docs = {}
        places = {}
        for machine in machines:
            workcenter = self.env['mrp.workcenter'].search([('machine_settings_id', '=', machine.id)], limit=1)
            if not workcenter: continue
            places[machine.id] = (machine, workcenter)
            self._collect_machine(machine, workcenter, now_utc, runtimes, live_windows, line_docs)

        facts = {}
        self._add_line_counts(facts, line_docs, cnt_ids_tuple)
        for (m_id, p_name, key), m_name, t_name, sum_val, cum_val in self._fetch_window_counts(live_windows, valid_tags):
            sig = sig_map.get((m_name, t_name))
            if not sig:
                continue
            qty = float(cum_val if sig['is_cum'] else sum_val)
            if qty > 0:
                fact_id = (m_id, p_name, key, sig['cnt'].id)
                facts[fact_id] = facts.get(fact_id, 0.0) + qty

        names = self._slice_names({key for (_m, _p, key) in runtimes} | {fact[2] for fact in facts})
        counts = {count.id: count for count in self.env['mes.counts'].browse(cnt_ids_tuple)}

        runtime_rows = []
        for (m_id, p_name, key), run_hours in runtimes.items():
            machine, workcenter = places[m_id]
            runtime_rows.append(dict(
                self._slice_values(machine, workcenter, p_name, key, names),
                **self._shared_labels(machine.name, p_name, key, names),
                row_kind='runtime',
                run_hours=run_hours,
            ))

        fact_rows = []
        for (m_id, p_name, key, count_id), qty in facts.items():
            if qty <= 0:
                continue
            machine, workcenter = places[m_id]
            count = counts[count_id]
            hierarchy = self._resolve_path(count.parent_path or str(count_id)) or [count.name]
            run_hours = runtimes.get((m_id, p_name, key), 0.0)
            fact_rows.append(dict(
                self._slice_values(machine, workcenter, p_name, key, names),
                **self._shared_labels(machine.name, p_name, key, names),
                row_kind='fact',
                count_id=count_id,
                qty=qty,
                qty_per_hour=qty / run_hours if run_hours > 0 else 0.0,
                row_group_label=self._count_label(self._slice_label_parts(machine.name, key, names, 'row'),
                                                  count, hierarchy, p_name, 'row'),
                col_group_label=self._count_label(self._slice_label_parts(machine.name, key, names, 'col'),
                                                  count, hierarchy, p_name, 'col'),
            ))

        fact_rows = self._limit_fact_rows(fact_rows, runtime_rows, ('qty',))
        Line._insert_rows(runtime_rows + fact_rows)

        measures = []
        if self.show_qty: measures.append('qty')
        if self.show_qty_per_hour: measures.append('qty_per_hour')

        return {
            'name': 'Reject Matrix',
            'type': 'ir.actions.act_window',
            'res_model': 'mes.reject.report.line',
            'view_mode': 'pivot,graph,tree',
            'domain': [('user_id', '=', self.env.user.id), ('row_kind', '=', 'fact')],
            'context': self._build_skd_context(measures or ['qty'])
        }


class MesRejectReportLine(models.TransientModel):
    _name = 'mes.reject.report.line'
    _inherit = ['mes.report.line.mixin']
    _description = 'Reject Report Matrix Line'
    _sum_fields = ('qty',)
    _rate_fields = ('qty_per_hour',)

    count_id = fields.Many2one('mes.counts', string="Reject Count")
    count_parent_id = fields.Many2one(related='count_id.parent_id', store=True, string="Count Group")
    count_stream_id = fields.Many2one(related='count_id.stream_id', store=True, string="Stream")
    count_part_id = fields.Many2one(related='count_id.part_id', store=True, string="Part")
    count_piece_id = fields.Many2one(related='count_id.piece_id', store=True, string="Piece")
    count_is_module = fields.Boolean(related='count_id.is_module_count', store=True, string="Is Module Count")
    count_wheel = fields.Integer(related='count_id.wheel', store=True, string="Wheel Number")
    count_module = fields.Integer(related='count_id.module', store=True, string="Module Number")

    qty = fields.Float(string="Quantity", group_operator="sum", digits=(16, 0))
    qty_per_hour = fields.Float(string="Qty per Hour", group_operator="sum", digits=(16, 0))

    @api.model
    def _cell_measures(self, sums, run_hours):
        return {
            'run_hours': run_hours,
            'qty_per_hour': sums['qty'] / run_hours if run_hours > 0 else 0.0,
        }
