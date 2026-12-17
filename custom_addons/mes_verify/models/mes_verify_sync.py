import json
import logging
import time
from datetime import datetime, timedelta

import psycopg2
import pytz
import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..tools.verify_batch import parse_batch
from ..tools.verify_source import VerifyAuthError, VerifyError, VerifyOutOfTime
from .mes_production_report import SYNC_CONTEXT

_logger = logging.getLogger(__name__)

VERIFY_LOCK = 731901
INTERACTIVE_SECONDS = 100
FINAL_SYNC_ATTEMPTS = 3
QC_DETAIL_ATTEMPTS = 3
LOCK_TIMEOUT = '3s'
LONG_STEP_MIN_SECONDS = 15
QC_LOADS_PER_RUN = 10
COMPANY_WRITE_ATTEMPTS = 3
RECONCILIATION_RETRY = timedelta(minutes=10)
RECONCILIATION_WINDOW = timedelta(days=3)
ONE_SECOND = timedelta(seconds=1)
FAILURES = (VerifyError, requests.RequestException)


def error_text(error):
    return (str(error) or error.__class__.__name__)[:250]


def sort_moment(moment):
    return moment or datetime.min


def number_key(text):
    return int(text) if str(text or '').isdigit() else -1


class MesVerifySync(models.AbstractModel):
    _name = 'mes.verify.sync'
    _description = 'VerifySystem Sync'

    @api.model
    def _cron_sync(self):
        for company in self.env['res.company'].sudo().search([('verify_enabled', '=', True)]):
            self._sync_company(company)

    def _sync_company(self, company):
        cr = self.env.cr
        cr.execute("SELECT pg_try_advisory_lock(%s)", (VERIFY_LOCK,))
        if not cr.fetchone()[0]:
            _logger.info("Verify sync for %s skipped: another Verify request is running", company.name)
            return
        started = time.monotonic()
        source = None
        try:
            source = company._verify_source()
            jobs = source.active_jobs()
            self._apply_jobs(company, jobs, fields.Datetime.now())
            self._close_finished_shifts(company)
            cr.commit()
            self._keep_session(company, source)
            tried = self._long_step(company, source)
            self._keep_session(company, source)
            self._reconciliation_step(company, source)
            cr.commit()
            self._load_qc_batch(company, source, tried=tried)
            self._keep_session(company, source)
            self._write_company(company, {
                'verify_last_sync': fields.Datetime.now(),
                'verify_last_seconds': time.monotonic() - started,
                'verify_last_error': False,
            })
        except Exception as error:
            cr.rollback()
            self.env.invalidate_all()
            _logger.warning("Verify sync for %s failed: %s", company.name, error, exc_info=not isinstance(error, FAILURES))
            values = {
                'verify_last_sync': fields.Datetime.now(),
                'verify_last_seconds': time.monotonic() - started,
                'verify_last_error': error_text(error),
            }
            if isinstance(error, VerifyAuthError):
                values['verify_session'] = False
            self._write_company(company, values)
        finally:
            cr.execute("SELECT pg_advisory_unlock(%s)", (VERIFY_LOCK,))
            cr.commit()

    def _run_interactive(self, company, action):
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s)", (VERIFY_LOCK,))
        if not self.env.cr.fetchone()[0]:
            raise UserError(_("Odoo is reading VerifySystem right now. Try again in a minute."))
        source = company.sudo()._verify_source(INTERACTIVE_SECONDS)
        try:
            result = action(source)
        except VerifyOutOfTime as error:
            raise UserError(_("VerifySystem did not answer in time: %s", error)) from error
        except FAILURES as error:
            raise UserError(_("VerifySystem request failed: %s", error_text(error))) from error
        company.sudo()._verify_keep_session(source)
        return result

    def _write_company(self, company, values):
        cr = self.env.cr
        cr.commit()
        for attempt in range(1, COMPANY_WRITE_ATTEMPTS + 1):
            try:
                company.sudo().write(values)
                cr.commit()
                return True
            except psycopg2.errors.SerializationFailure:
                cr.rollback()
                self.env.invalidate_all()
                _logger.info("Verify sync state for %s was changed at the same time, attempt %s of %s",
                             company.name, attempt, COMPANY_WRITE_ATTEMPTS)
        _logger.warning("Verify sync state for %s was not saved: %s", company.name, sorted(values))
        return False

    def _keep_session(self, company, source):
        state = source.state() or False
        if state != (company.sudo().verify_session or False):
            self._write_company(company, {'verify_session': state})

    def _long_step(self, company, source):
        tried = []
        if source.clock.left() < LONG_STEP_MIN_SECONDS:
            return tried
        qc = self._next_qc(company)
        report = self._next_snapshot(company)
        if qc and (company.verify_last_heavy == 'snapshot' or not report):
            heavy = 'qc'
            tried = self._load_qc_batch(company, source, limit=1)
            if not tried:
                return tried
        elif report:
            heavy = 'snapshot'
            self._snapshot(report, source)
        else:
            return tried
        self._write_company(company, {'verify_last_heavy': heavy})
        return tried

    def _load_qc_batch(self, company, source, limit=QC_LOADS_PER_RUN, tried=None):
        tried = list(tried or [])
        loaded = []
        while len(loaded) < limit and source.clock.left() >= LONG_STEP_MIN_SECONDS:
            qc = self._next_qc(company, exclude=tried)
            if not qc:
                break
            try:
                self._load_qc(qc, source)
            except VerifyOutOfTime:
                self.env.cr.rollback()
                break
            tried.append(qc.id)
            loaded.append(qc.id)
            self.env.cr.commit()
        return loaded

    def _reconciliation_step(self, company, source):
        if source.clock.left() < LONG_STEP_MIN_SECONDS:
            return
        report = self._next_reconciliation(company)
        if report:
            self._reconcile(report, source)

    def _next_reconciliation(self, company):
        now = fields.Datetime.now()
        candidates = self.env['mes.production.report'].sudo().search([
            ('company_id', '=', company.id),
            ('verify_line_id', '!=', False),
            ('reconciled_at', '=', False),
            ('create_date', '>', now - RECONCILIATION_WINDOW),
            '|', ('reconciliation_checked_at', '=', False),
            ('reconciliation_checked_at', '<', now - RECONCILIATION_RETRY),
        ], order='reconciliation_checked_at asc nulls first, id')
        for report in candidates:
            if report.verify_state != 'open':
                return report
            end = self._shift_end(report)
            if end and end <= now:
                return report
        return candidates.browse()

    def _reconcile(self, report, source):
        report = report.sudo()
        checked = fields.Datetime.now()
        try:
            info = source.job_reconciliation(report._verify_job())
        except NotImplementedError:
            return
        except VerifyAuthError:
            raise
        except FAILURES as error:
            report.with_context(**{SYNC_CONTEXT: True}).write(
                {'reconciliation_checked_at': checked, 'verify_error': error_text(error)})
            return
        values = {'reconciliation_checked_at': checked}
        moment = report.company_id._verify_to_utc(info.reconciled)
        if moment:
            values.update(reconciled_at=moment, reconciled_by=info.reconciled_by or False, end_time=moment,
                          end_source='reconciliation')
            if report.verify_state == 'open':
                values['verify_state'] = 'closing'
        report.with_context(**{SYNC_CONTEXT: True}).write(values)

    def _next_qc(self, company, exclude=()):
        return self.env['mes.production.qc'].sudo().search([
            ('report_id.company_id', '=', company.id),
            ('details_state', '=', 'pending'),
            ('id', 'not in', list(exclude)),
        ], order='details_attempts, check_time desc, id desc', limit=1)

    def _next_snapshot(self, company):
        Report = self.env['mes.production.report'].sudo()
        closing = Report.search([
            ('company_id', '=', company.id),
            ('verify_state', '=', 'closing'),
        ], order='end_time, id', limit=1)
        if closing:
            return closing
        line = self.env['mes.verify.line'].sudo().search([
            ('company_id', '=', company.id),
            ('workcenter_id', '!=', False),
            ('report_id.verify_state', '=', 'open'),
        ], order='snapshot_tried_at asc nulls first, id', limit=1)
        return line.report_id

    def _apply_jobs(self, company, jobs, received):
        latest = {}
        for job in jobs:
            key = job.line_id or job.line_name
            if key and (key not in latest or job.parent_job_id > latest[key].parent_job_id):
                latest[key] = job
        workcenters = self.env['mrp.workcenter'].sudo().search([
            ('company_id', '=', company.id),
            ('verify_line_code', '!=', False),
        ])
        by_code = {workcenter.verify_line_code.strip().lower(): workcenter for workcenter in workcenters}
        for job in latest.values():
            workcenter = by_code.get(job.line_id.lower()) or by_code.get(job.line_name.lower()) \
                or self.env['mrp.workcenter']
            line = self._line_for(company, job.line_id or job.line_name, job.line_name)
            mapping = self._mapping_for(company, job, received)
            self._apply_line(company, line, workcenter, job, mapping, received)

    def _line_for(self, company, line_id, name):
        Line = self.env['mes.verify.line'].sudo()
        line = Line.search([('company_id', '=', company.id), ('verify_line_id', '=', line_id)], limit=1)
        if not line:
            line = Line.create({'company_id': company.id, 'verify_line_id': line_id, 'name': name or line_id})
        elif name and line.name != name:
            line.name = name
        return line

    def _mapping_for(self, company, job, received):
        Mapping = self.env['mes.verify.product'].sudo()
        if not job.outer_product_name:
            return Mapping
        mapping = Mapping.search([('company_id', '=', company.id), ('name', '=', job.outer_product_name)], limit=1)
        values = {'last_seen_at': received, 'last_line_name': job.line_name,
                  'verify_product_code': job.outer_product_id or False}
        if mapping:
            mapping.write(values)
        else:
            mapping = Mapping.create(dict(values, company_id=company.id, name=job.outer_product_name))
        return mapping

    def _apply_line(self, company, line, workcenter, job, mapping, received):
        started = company._verify_to_utc(job.started)
        since = started or received
        values = {'seen_at': received, 'workcenter_id': workcenter.id or False, 'mapping_id': mapping.id or False}
        new_job = line.job_id != job.parent_job_id
        if new_job:
            if line.report_id.verify_state == 'open':
                closing = {'verify_state': 'closing'}
                if not line.report_id.reconciled_at:
                    closing.update(end_time=since, end_source='next_job')
                line.report_id.with_context(**{SYNC_CONTEXT: True}).write(closing)
            values.update({
                'job_id': job.parent_job_id,
                'outer_job_id': job.outer_job_id,
                'outer_matrix_id': job.outer_matrix_id,
                'shipper_job_id': job.shipper_job_id,
                'shipper_matrix_id': job.shipper_matrix_id,
                'order_number': job.order_number,
                'batch': job.batch,
                'job_changed_at': since,
                'job_time_is_receipt': not started,
                'report_id': False,
                'last_shipper_serial': False,
                'last_shipper_number': False,
                'last_shipper_at': False,
                'last_outer_serial': False,
                'last_outer_at': False,
                'last_qc_id': False,
                'last_qc_outer_serial': False,
                'last_qc_at': False,
                'last_qc_status': False,
                'snapshot_at': False,
                'snapshot_tried_at': False,
                'error': False,
            })
            if job.outer_product_name != (line.verify_product_name or ''):
                values.update({
                    'verify_product_name': job.outer_product_name,
                    'verify_product_code': job.outer_product_id,
                    'product_changed_at': since,
                    'product_time_is_receipt': not started,
                    'override_pending': bool(line.verify_product_name),
                })
            values['shipper_product_name'] = job.shipper_product_name
        line.write(values)
        if not new_job and line.report_id.end_source == 'shift_end' and line.report_id.verify_state != 'open':
            line.error = _("Job %(job)s is still open in Verify although its shift ended.", job=line.job_id)
        if workcenter and not line.report_id:
            line.report_id = self._report_for(company, line, workcenter, job, mapping, since)
        if line.override_pending and workcenter and mapping.product_id and company.verify_apply_products:
            self._apply_override(line, workcenter, mapping.product_id)
        report = line.report_id
        if report and mapping and report.verify_mapping_id != mapping:
            report.with_context(**{SYNC_CONTEXT: True}).verify_mapping_id = mapping
        if report and not report.product_id and report.product_origin != 'manual' and mapping.product_id:
            report.with_context(**{SYNC_CONTEXT: True}).product_id = mapping.product_id

    def _report_for(self, company, line, workcenter, job, mapping, since):
        Report = self.env['mes.production.report'].sudo().with_context(
            **{SYNC_CONTEXT: True, 'mail_create_nolog': True, 'tracking_disable': True})
        report = Report.search([('company_id', '=', workcenter.company_id.id),
                                ('verify_job_id', '=', job.parent_job_id)], limit=1)
        if report:
            return report
        shift, day = self._batch_shift(workcenter, job.batch, since)
        if not shift:
            shift, day = self._shift_at(workcenter, since)
        if not shift:
            line.error = _("No shift covers %s on %s; the packing report waits for a shift.",
                           fields.Datetime.to_string(since), workcenter.name)
            return Report
        return Report.create({
            'name': job.batch or str(job.parent_job_id),
            'date': day,
            'machine_id': workcenter.id,
            'shift_id': shift.id,
            'shift_from_verify': True,
            'product_id': mapping.product_id.id or False,
            'product_origin': 'verify',
            'job_number': str(job.parent_job_id),
            'start_time': self._shift_start(workcenter, shift, day),
            'company_id': workcenter.company_id.id,
            'verify_job_id': job.parent_job_id,
            'verify_line_id': line.id,
            'verify_outer_job_id': job.outer_job_id,
            'verify_outer_matrix_id': job.outer_matrix_id,
            'verify_shipper_job_id': job.shipper_job_id,
            'verify_shipper_matrix_id': job.shipper_matrix_id,
            'batch': job.batch,
            'order_number': job.order_number,
            'verify_product_name': job.outer_product_name,
            'verify_mapping_id': mapping.id or False,
            'shipper_product_name': job.shipper_product_name,
            'verify_state': 'open',
        })

    def _company_shifts(self, workcenter):
        shifts = self.env['mes.shift'].sudo().search([('company_id', '=', workcenter.company_id.id)],
                                                     order='start_hour asc, id asc')
        return shifts.filtered(lambda shift: not shift.workcenter_ids or workcenter in shift.workcenter_ids)

    def _batch_shift(self, workcenter, batch, moment):
        parsed = parse_batch(batch)
        shifts = self._company_shifts(workcenter)
        if not parsed or not 1 <= parsed.shift <= len(shifts):
            return self.env['mes.shift'], None
        shift = shifts[parsed.shift - 1]
        days = (parsed.day, parsed.day - timedelta(days=1))
        return shift, min(days, key=lambda day: self._distance_to_shift(workcenter, shift, day, moment))

    def _distance_to_shift(self, workcenter, shift, day, moment):
        start = self._shift_start(workcenter, shift, day)
        end = start + timedelta(hours=shift.duration)
        if moment < start:
            return start - moment
        return max(moment - end, timedelta(0))

    def _close_finished_shifts(self, company):
        now = fields.Datetime.now()
        reports = self.env['mes.production.report'].sudo().search([
            ('company_id', '=', company.id),
            ('verify_line_id', '!=', False),
            ('verify_state', '=', 'open'),
        ])
        for report in reports:
            end = self._shift_end(report)
            if not end or end > now:
                continue
            values = {'verify_state': 'closing'}
            if not report.reconciled_at:
                values.update(end_time=end, end_source='shift_end')
            report.with_context(**{SYNC_CONTEXT: True}).write(values)

    def _shift_start(self, workcenter, shift, day):
        zone = pytz.timezone(workcenter.company_id.tz or 'UTC')
        local = datetime.combine(day, datetime.min.time()) + timedelta(hours=shift.start_hour)
        return zone.localize(local.replace(second=0, microsecond=0), is_dst=False).astimezone(pytz.utc).replace(
            tzinfo=None)

    def _shift_end(self, report):
        if not report.shift_id or not report.date:
            return None
        return self._shift_start(report.machine_id, report.shift_id, report.date) + timedelta(
            hours=report.shift_id.duration)

    def _shift_at(self, workcenter, moment):
        zone = pytz.timezone(workcenter.company_id.tz or 'UTC')
        local = pytz.utc.localize(moment).astimezone(zone).replace(tzinfo=None)
        hour = local.hour + local.minute / 60.0 + local.second / 3600.0
        shifts = self.env['mes.shift'].sudo().search([('company_id', '=', workcenter.company_id.id)])
        for shift in shifts:
            if shift.workcenter_ids and workcenter not in shift.workcenter_ids:
                continue
            if shift.start_hour < shift.end_hour and shift.start_hour <= hour < shift.end_hour:
                return shift, local.date()
            if shift.start_hour > shift.end_hour:
                if hour >= shift.start_hour:
                    return shift, local.date()
                if hour < shift.end_hour:
                    return shift, local.date() - timedelta(days=1)
        return self.env['mes.shift'], local.date()

    def _apply_override(self, line, workcenter, product):
        start = line.product_changed_at
        spans = workcenter._product_spans(start, start + ONE_SECOND)
        if spans and spans[-1][2] == product.id:
            line.override_pending = False
            return
        Override = self.env['mes.product.override'].sudo()
        values = {
            'workcenter_id': workcenter.id,
            'product_id': product.id,
            'date_start': start,
            'date_end': False,
            'kind': 'correction',
            'origin': 'verify',
            'employee_id': False,
            'user_id': self.env.uid,
            'changed_at': fields.Datetime.now(),
            'verify_job_id': line.job_id,
            'note': _("VerifySystem: %(product)s, job %(job)s, batch %(batch)s",
                      product=line.verify_product_name, job=line.job_id, batch=line.batch or '-'),
        }
        entry = Override.search([('workcenter_id', '=', workcenter.id), ('date_start', '=', start)], limit=1)
        if entry:
            entry.write(values)
        else:
            entry = Override.create(values)
        line.write({'override_pending': False, 'override_id': entry.id})
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
                self.env['mes.product.engine'].sudo()._rebuild_dirty(workcenter)
        except Exception:
            _logger.warning("Verify product change on %s saved; history will be rebuilt by the cron",
                            workcenter.name, exc_info=True)

    def _snapshot(self, report, source):
        report = report.sudo()
        line = report.verify_line_id
        tried = fields.Datetime.now()
        started = time.monotonic()
        try:
            snapshot = source.job_snapshot(report._verify_job())
        except VerifyAuthError:
            raise
        except FAILURES as error:
            self._snapshot_failed(report, line, tried, time.monotonic() - started, error)
            return
        if not snapshot.outers and report.outer_all_ids.filtered(lambda outer: not outer.verify_missing):
            self._snapshot_failed(report, line, tried, time.monotonic() - started, VerifyError(
                "Verify returned no outers for a job that already has outers; the last data is kept"))
            return
        received = fields.Datetime.now()
        self._apply_snapshot(report, snapshot, received)
        if line and line.report_id == report:
            line.write({'snapshot_at': received, 'snapshot_tried_at': tried,
                        'snapshot_seconds': time.monotonic() - started, 'error': False})

    def _snapshot_failed(self, report, line, tried, seconds, error):
        message = error_text(error)
        values = {'verify_error': message}
        if report.verify_state == 'closing':
            attempts = report.verify_attempts + 1
            values['verify_attempts'] = attempts
            if attempts >= FINAL_SYNC_ATTEMPTS:
                values['verify_state'] = 'done'
        report.with_context(**{SYNC_CONTEXT: True}).write(values)
        if line and line.report_id == report:
            line.write({'snapshot_tried_at': tried, 'snapshot_seconds': seconds, 'error': message})

    def _apply_snapshot(self, report, snapshot, received):
        company = report.company_id
        to_utc = company._verify_to_utc
        Shipper = self.env['mes.production.shipper'].sudo()
        Outer = self.env['mes.production.outer'].sudo()
        shippers = {shipper.name: shipper for shipper in report.shipper_ids}
        outers = {outer.name: outer for outer in report.outer_all_ids}
        seen_shippers = set()
        seen_outers = set()

        for item in snapshot.shippers:
            seen_shippers.add(item.serial)
            moment = to_utc(item.moment)
            values = {'number': max(number_key(item.number), 0),
                      'raw_data': json.dumps(item.raw, ensure_ascii=False, sort_keys=True),
                      'verify_missing': False}
            record = shippers.get(item.serial)
            if record:
                if moment and (record.scanned_at_is_receipt or record.scanned_at != moment):
                    values.update(scanned_at=moment, scanned_at_is_receipt=False)
                record.write(values)
            else:
                shippers[item.serial] = Shipper.create(dict(
                    values, report_id=report.id, name=item.serial, from_verify=True,
                    scanned_at=moment or received, scanned_at_is_receipt=not moment))

        for item in snapshot.outers:
            seen_outers.add(item.serial)
            moment = to_utc(item.moment)
            shipper = shippers.get(item.shipper_serial) if item.shipper_serial else Shipper
            if item.shipper_serial and not shipper:
                shipper = Shipper.create({'report_id': report.id, 'name': item.shipper_serial, 'from_verify': True,
                                          'scanned_at': received, 'scanned_at_is_receipt': True})
                shippers[item.shipper_serial] = shipper
                seen_shippers.add(item.shipper_serial)
            values = {'number': item.number or False, 'shipper_id': shipper.id or False,
                      'raw_data': json.dumps(item.raw, ensure_ascii=False, sort_keys=True),
                      'verify_missing': False}
            record = outers.get(item.serial)
            values['has_qc'] = item.has_qc or bool(record and record.qc_id)
            if record:
                if moment and (record.scanned_at_is_receipt or record.scanned_at != moment):
                    values.update(scanned_at=moment, scanned_at_is_receipt=False)
                record.write(values)
            else:
                record = Outer.create(dict(values, report_id=report.id, name=item.serial, from_verify=True,
                                           scanned_at=moment or received, scanned_at_is_receipt=not moment))
                outers[item.serial] = record
            if item.has_qc:
                self._qc_for(report, record, item, to_utc(item.qc_moment), received)

        for serial, record in shippers.items():
            if serial not in seen_shippers and not record.verify_missing:
                record.verify_missing = True
            record.qty = len(record.outer_ids)
        for serial, record in outers.items():
            if serial not in seen_outers and not record.verify_missing:
                record.verify_missing = True

        report_values = {
            'verify_synced_at': received,
            'verify_version': snapshot.version or False,
            'verify_error': False,
            'verify_planned_outers': snapshot.planned_outers,
            'verify_units_per_outer': snapshot.units_per_outer,
            'verify_outers_per_shipper': snapshot.outers_per_shipper,
            'verify_qc_form': snapshot.qc_form or False,
            'verify_total_rejects': snapshot.total_rejects,
            'verify_total_found': snapshot.total_found,
        }
        scanned = report.outer_all_ids.filtered(lambda outer: not outer.scanned_at_is_receipt).mapped('scanned_at')
        if scanned and (not report.start_from_scan or min(scanned) != report.start_time):
            report_values.update(start_time=min(scanned), start_from_scan=True)
        if report.verify_state == 'closing':
            report_values['verify_state'] = 'done'
        self._shift_from_outers(report, report_values)
        report.with_context(**{SYNC_CONTEXT: True}).write(report_values)
        self._update_line_tail(report, snapshot, received)

    def _qc_for(self, report, outer, item, qc_moment, received):
        QC = self.env['mes.production.qc'].sudo()
        qc = outer.qc_id
        if not qc:
            qc = QC.create({
                'report_id': report.id,
                'outer_id': outer.id,
                'check_time': qc_moment or received,
                'check_time_is_receipt': not qc_moment,
                'checked_by': False,
                'verify_status': item.qc_status or False,
                'details_state': 'pending',
            })
            outer.qc_id = qc
            return qc
        values = {}
        if qc_moment and (qc.check_time_is_receipt or qc.check_time != qc_moment):
            values.update(check_time=qc_moment, check_time_is_receipt=False)
        if (item.qc_status or False) != (qc.verify_status or False):
            values.update(verify_status=item.qc_status or False, details_state='pending', details_attempts=0)
        if values:
            qc.write(values)
        return qc

    def _shift_from_outers(self, report, values):
        if not report.shift_from_verify or report.verify_state != 'open' or parse_batch(report.batch):
            return
        packed = report.outer_all_ids.filtered(lambda outer: not outer.scanned_at_is_receipt).mapped('scanned_at')
        if not packed:
            return
        shift, day = self._shift_at(report.machine_id, min(packed))
        if shift and (shift != report.shift_id or day != report.date):
            values.update(shift_id=shift.id, date=day)

    def _update_line_tail(self, report, snapshot, received):
        line = report.verify_line_id
        if not line or line.report_id != report:
            return
        to_utc = report.company_id._verify_to_utc
        values = {}
        if snapshot.shippers:
            last = max(snapshot.shippers, key=lambda item: (sort_moment(item.moment), number_key(item.number)))
            if last.serial != line.last_shipper_serial or last.moment:
                moment = to_utc(last.moment)
                keep = last.serial == line.last_shipper_serial and not moment
                values.update({
                    'last_shipper_serial': last.serial,
                    'last_shipper_number': last.number or False,
                    'last_shipper_at': line.last_shipper_at if keep else moment or received,
                    'last_shipper_is_receipt': line.last_shipper_is_receipt if keep else not moment,
                })
        if snapshot.outers:
            last = max(snapshot.outers, key=lambda item: sort_moment(item.moment))
            moment = to_utc(last.moment)
            keep = last.serial == line.last_outer_serial and not moment
            values.update({
                'last_outer_serial': last.serial,
                'last_outer_at': line.last_outer_at if keep else moment or received,
                'last_outer_is_receipt': line.last_outer_is_receipt if keep else not moment,
            })
        checked = [item for item in snapshot.outers if item.has_qc]
        if checked:
            last = max(checked, key=lambda item: (sort_moment(item.qc_moment), sort_moment(item.moment)))
            outer = report.outer_all_ids.filtered(lambda record: record.name == last.serial)[:1]
            values.update({
                'last_qc_id': outer.qc_id.id or False,
                'last_qc_outer_serial': last.serial,
                'last_qc_at': outer.qc_id.check_time or False,
                'last_qc_is_receipt': outer.qc_id.check_time_is_receipt,
                'last_qc_status': last.qc_status or False,
            })
        if values:
            line.write(values)

    def _load_qc(self, qc, source):
        qc = qc.sudo()
        report = qc.report_id
        try:
            detail = source.outer_qc(qc.outer_id.name, report.verify_outer_matrix_id, report.verify_qc_form or '')
        except (VerifyAuthError, VerifyOutOfTime):
            raise
        except FAILURES as error:
            attempts = qc.details_attempts + 1
            qc.write({
                'details_attempts': attempts,
                'details_error': error_text(error),
                'details_state': 'failed' if attempts >= QC_DETAIL_ATTEMPTS else 'pending',
            })
            return
        catalog = self.env['mes.defect']._by_verify_code(detail.defects)
        lines = [(5, 0, 0)]
        for code, (found, rejected) in sorted(detail.defects.items()):
            lines.append((0, 0, {'verify_code': code, 'defect_id': catalog.get(code, False),
                                 'found': found, 'rejected': rejected}))
        qc.write({
            'defect_ids': lines,
            'verify_operator': detail.operator or False,
            'form_time': report.company_id._verify_to_utc(detail.checked),
            'total_found': detail.total_found,
            'total_rejected': detail.total_rejected,
            'form_status': detail.form_status or False,
            'details_state': 'loaded',
            'details_error': False,
        })

    @api.model
    def _load_lines(self, company, source):
        Line = self.env['mes.verify.line'].sudo()
        items = source.lines()
        for item in items:
            line = Line.search([('company_id', '=', company.id), ('verify_line_id', '=', item.line_id)], limit=1)
            if line:
                line.name = item.name or line.name
            else:
                Line.create({'company_id': company.id, 'verify_line_id': item.line_id, 'name': item.name or item.line_id})
        workcenters = self.env['mrp.workcenter'].sudo().search([
            ('company_id', '=', company.id), ('verify_line_code', '!=', False)])
        by_code = {workcenter.verify_line_code.strip().lower(): workcenter for workcenter in workcenters}
        for line in Line.search([('company_id', '=', company.id)]):
            workcenter = by_code.get(line.verify_line_id.lower()) or by_code.get(line.name.lower())
            if workcenter != line.workcenter_id:
                line.workcenter_id = workcenter
        return len(items)
