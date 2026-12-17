import hashlib
import logging
from datetime import timedelta

import pytz

from odoo import models, fields, api, _

from .mes_timeline import FAR_FUTURE, cut_timeline, intersect

_logger = logging.getLogger(__name__)

FILL_BATCH = 40
COUNT_TIME_FORMAT = '%Y-%m-%d %H:%M:%S.%f'


class MesPerformanceLoginCount(models.Model):
    _name = 'mes.performance.login.count'
    _description = 'Counts By Login'
    _order = 'date_start desc, id'

    performance_id = fields.Many2one('mes.machine.performance', string='Shift Report', required=True,
                                     ondelete='cascade', index=True)
    workcenter_id = fields.Many2one('mrp.workcenter', string='Machine', index=True)
    shift_id = fields.Many2one('mes.shift', string='Shift')
    shift_date = fields.Date(string='Shift Date', index=True)
    login_entry_id = fields.Many2one('mes.performance.login.entry', string='Login', ondelete='set null',
                                     index=True)
    employee_id = fields.Many2one('hr.employee', string='Employee', index=True,
                                  help="Empty when nobody was logged in on the machine.")
    role = fields.Selection(related='login_entry_id.role', store=True, string='Role')
    employee_department_id = fields.Many2one(related='employee_id.department_id', store=True,
                                             string='Department')
    employee_job_id = fields.Many2one(related='employee_id.job_id', store=True, string='Job Position')
    product_id = fields.Many2one('product.product', string='Product', index=True)
    product_categ_id = fields.Many2one(related='product_id.categ_id', store=True, string='Product Category')
    date_start = fields.Datetime(string='From', required=True)
    date_end = fields.Datetime(string='Until', required=True)
    count_id = fields.Many2one('mes.counts', string='Count', required=True, index=True)
    count_parent_id = fields.Many2one(related='count_id.parent_id', store=True, string='Count Group')
    qty = fields.Float(string='Quantity', group_operator='sum')


class MrpWorkcenter(models.Model):
    _inherit = 'mrp.workcenter'

    def _login_spans(self, start, end):
        self.ensure_one()
        rows = self.env['mes.performance.login.entry'].sudo().search_read([
            ('workcenter_id', '=', self.id),
            ('login_at', '<', end),
            '|', ('logout_at', '=', False), ('logout_at', '>', start),
        ], ['login_at', 'logout_at', 'employee_id', 'role'], order='login_at, id')
        return [(row['login_at'], row['logout_at'] or FAR_FUTURE,
                 (row['id'], row['employee_id'][0] if row['employee_id'] else None, row['role'] or None))
                for row in rows]

    def _product_spans(self, start, end):
        return []

    def _attribution_segments(self, start, end):
        self.ensure_one()
        return cut_timeline(start, end, [self._login_spans(start, end), self._product_spans(start, end)])


class MesMachinePerformance(models.Model):
    _inherit = 'mes.machine.performance'

    login_count_ids = fields.One2many('mes.performance.login.count', 'performance_id',
                                      string='Counts By Login')
    login_counts_state = fields.Selection([
        ('filled', 'Filled'),
        ('queued', 'Queued'),
        ('failed', 'Failed'),
    ], string='Counts By Login Status', readonly=True, copy=False, index=True)
    login_counts_signature = fields.Char(readonly=True, copy=False)

    def _close_shift_and_calculate_totals(self, shift_start_loc, shift_end_loc, shift_end_utc):
        result = super()._close_shift_and_calculate_totals(shift_start_loc, shift_end_loc, shift_end_utc)
        if self.exists() and self.state == 'done':
            self._fill_login_counts_safely()
        return result

    def _shift_window_utc(self):
        self.ensure_one()
        start_local, end_local = self._get_local_shift_times()
        return self._get_utc_time(start_local), self._get_utc_time(end_local)

    def _shift_overlaps(self, start, end):
        shift_start, shift_end = self._shift_window_utc()
        return shift_start < end and shift_end > start

    def _login_count_bounds(self):
        start, shift_end = self._shift_window_utc()
        return start, min(shift_end, fields.Datetime.now())

    def _login_segments(self):
        self.ensure_one()
        start, end = self._login_count_bounds()
        return self.machine_id._attribution_segments(start, end) if end > start else []

    @staticmethod
    def _segments_signature(segments):
        text = ';'.join(
            f"{start.isoformat()}|{end.isoformat()}|{login[0] if login else ''}|"
            f"{login[1] if login else ''}|{product_id or ''}"
            for start, end, (login, product_id) in segments)
        return hashlib.sha1(text.encode()).hexdigest()

    def _count_signals_by_tag(self, machine):
        signals = {}
        for signal in machine.count_tag_ids:
            if signal.count_id and signal.tag_name and signal.tag_name not in signals:
                signals[signal.tag_name] = signal
        return signals

    def _login_count_values(self, segments):
        self.ensure_one()
        workcenter = self.machine_id
        machine = workcenter.machine_settings_id
        start, end = self._login_count_bounds()
        signals = self._count_signals_by_tag(machine) if machine else {}
        if not signals or not segments:
            return []

        working, _planned = machine._get_planned_working_intervals(start, end, workcenter)
        local_tz = pytz.timezone(workcenter.company_id.tz or 'UTC')
        to_local = lambda moment: pytz.utc.localize(moment).astimezone(local_tz).strftime(COUNT_TIME_FORMAT)
        common = {
            'performance_id': self.id,
            'workcenter_id': workcenter.id,
            'shift_id': self.shift_id.id,
            'shift_date': self.date,
        }
        values = []
        with self.env['mes.timescale.base']._connection() as connection:
            with connection.cursor() as cursor:
                for segment_start, segment_end, (login, product_id) in segments:
                    spans = [(to_local(span_start), to_local(span_end))
                             for span_start, span_end in intersect(working, segment_start, segment_end)]
                    if not spans:
                        continue
                    entry_id, employee_id, _role = login or (None, None, None)
                    totals = self._count_tag_totals(cursor, machine.name, spans)
                    for count_id, quantity in self._count_quantities(signals, totals).items():
                        values.append(dict(
                            common,
                            login_entry_id=entry_id or False,
                            employee_id=employee_id or False,
                            product_id=product_id or False,
                            date_start=segment_start,
                            date_end=segment_end,
                            count_id=count_id,
                            qty=quantity,
                        ))
        return values

    @api.model
    def _count_quantities(self, signals, totals):
        quantities = {}
        for tag_name, (sum_value, cumulative_value) in totals.items():
            signal = signals.get(tag_name)
            if not signal:
                continue
            quantity = cumulative_value if signal.is_cumulative else sum_value
            if quantity > 0:
                quantities[signal.count_id.id] = quantities.get(signal.count_id.id, 0.0) + quantity
        return quantities

    def _fill_login_counts(self):
        Line = self.env['mes.performance.login.count'].sudo()
        for doc in self:
            segments = doc._login_segments()
            values = doc._login_count_values(segments)
            doc.login_count_ids.sudo().unlink()
            if values:
                Line.create(values)
            doc.sudo().write({
                'login_counts_state': 'filled',
                'login_counts_signature': doc._segments_signature(segments),
            })

    def _fill_login_counts_safely(self):
        failed = self.browse()
        for doc in self:
            try:
                with self.env.cr.savepoint():
                    doc._fill_login_counts()
            except Exception:
                _logger.exception("LOGIN_COUNTS_FAIL | Doc: %s", doc.id)
                failed |= doc
        if failed:
            failed.sudo().write({'login_counts_state': 'failed'})
        return failed

    @api.model
    def _queue_login_counts(self, workcenter, start, end=FAR_FUTURE):
        domain = [
            ('machine_id', '=', workcenter.id),
            ('state', '=', 'done'),
            ('login_counts_state', '=', 'filled'),
            ('date', '>=', (start - timedelta(days=1)).date()),
        ]
        if end < FAR_FUTURE:
            domain.append(('date', '<=', (end + timedelta(days=1)).date()))
        affected = self.sudo().search(domain).filtered(
            lambda doc: doc._shift_overlaps(start, end)
            and doc._segments_signature(doc._login_segments()) != doc.login_counts_signature)
        if affected:
            affected.write({'login_counts_state': 'queued'})
        return affected

    @api.model
    def cron_fill_login_counts(self):
        docs = self.sudo().search([
            ('login_counts_state', '=', 'queued'),
            ('state', '=', 'done'),
        ], order='date desc, id desc', limit=FILL_BATCH)
        for doc in docs:
            doc._fill_login_counts_safely()
            self.env.cr.commit()

    def action_open_login_counts(self):
        self.ensure_one()
        action = self.env['ir.actions.actions']._for_xml_id('mes_core.action_mes_login_count')
        action['domain'] = [('performance_id', '=', self.id)]
        action['context'] = {}
        action['name'] = _("Counts By Login: %s", self.name)
        return action
