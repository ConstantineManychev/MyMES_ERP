import re

from odoo import _, api, fields, models

from ..tools.verify_source import VerifyJob

SYNC_CONTEXT = 'mes_verify_sync'
CONSUMER_PACK_FORM = 'OuterboxCP'
PACK_SIZE_PATTERN = re.compile(r'(\d+)\s*PK\b', re.IGNORECASE)
DETAIL_STATES = [
    ('pending', 'Waiting For Details'),
    ('loaded', 'Details Loaded'),
    ('failed', 'Details Failed'),
]


class MesProductionReport(models.Model):
    _inherit = 'mes.production.report'

    verify_job_id = fields.Integer(string='Verify Job', readonly=True, index=True, copy=False)
    verify_line_id = fields.Many2one('mes.verify.line', string='Verify Line', readonly=True, copy=False)
    verify_outer_job_id = fields.Integer(string='Outer Step Job', readonly=True, copy=False)
    verify_outer_matrix_id = fields.Integer(string='Outer Step Matrix', readonly=True, copy=False)
    verify_shipper_job_id = fields.Integer(string='Shipper Step Job', readonly=True, copy=False)
    verify_shipper_matrix_id = fields.Integer(string='Shipper Step Matrix', readonly=True, copy=False)
    batch = fields.Char(string='Batch', readonly=True, copy=False)
    order_number = fields.Char(string='Order', readonly=True, copy=False)
    verify_product_name = fields.Char(string='Verify Product', readonly=True, copy=False)
    verify_mapping_id = fields.Many2one('mes.verify.product', string='Verify Product Mapping', readonly=True,
                                        copy=False)
    cones_per_outer = fields.Integer(
        string='Cones Per Outer', compute='_compute_cones_per_outer', store=True, readonly=True,
        help="Verify units per outer; for consumer packs multiplied by the cones in one pack. Cones Per Outer on "
             "the Verify product overrides it.")
    verify_planned_outers = fields.Float(string='Planned Outers', digits=(16, 0), readonly=True, copy=False)
    verify_units_per_outer = fields.Integer(
        string='Verify Units Per Outer', readonly=True, copy=False,
        help="Cones in one outer, or packs in one outer for consumer packs, as Verify sends it.")
    verify_outers_per_shipper = fields.Integer(string='Outers Per Shipper', readonly=True, copy=False)
    verify_qc_form = fields.Char(string='Verify QC Form', readonly=True, copy=False)
    consumer_pack = fields.Boolean(string='Consumer Pack', compute='_compute_consumer_pack', store=True)
    verify_total_rejects = fields.Integer(string='Verify Rejects', readonly=True, copy=False,
                                          help="Rejects of the whole job as Verify counts them.")
    verify_total_found = fields.Integer(string='Verify Found', readonly=True, copy=False,
                                        help="Found of the whole job as Verify counts them.")
    planned_cones = fields.Float(string='Planned Cones', digits=(16, 0), compute='_compute_cone_totals')
    packed_cones = fields.Float(string='Packed Cones', digits=(16, 0), compute='_compute_cone_totals')
    remaining_cones = fields.Float(string='Remaining Cones', digits=(16, 0), compute='_compute_cone_totals')
    qc_rejected_total = fields.Integer(string='QC Rejected', compute='_compute_cone_totals',
                                       help="Rejected summed over the QC checks loaded in Odoo.")
    reconciled_at = fields.Datetime(string='Reconciled At', readonly=True, copy=False)
    end_source = fields.Selection([
        ('reconciliation', 'Reconciliation'),
        ('next_job', 'Next Job Started'),
        ('shift_end', 'Shift Ended'),
    ], string='Job End From', readonly=True, copy=False)
    reconciled_by = fields.Char(string='Reconciled By', readonly=True, copy=False)
    reconciliation_checked_at = fields.Datetime(string='Reconciliation Checked', readonly=True, copy=False)
    start_from_scan = fields.Boolean(string='Start Is First Scan', readonly=True, copy=False)
    shipper_product_name = fields.Char(string='Verify Shipper Product', readonly=True, copy=False)
    product_origin = fields.Selection([
        ('verify', 'From VerifySystem'),
        ('manual', 'Changed By A Manager'),
    ], string='Product Set By', readonly=True, copy=False)
    shift_from_verify = fields.Boolean(string='Shift From Verify Times', readonly=True, copy=False)
    verify_state = fields.Selection([
        ('open', 'Job Running'),
        ('closing', 'Waiting For Final Sync'),
        ('done', 'Final Sync Done'),
    ], string='Verify Sync', readonly=True, copy=False)
    verify_synced_at = fields.Datetime(string='Last Snapshot', readonly=True, copy=False)
    verify_version = fields.Char(string='Verify Queue Version', readonly=True, copy=False)
    verify_attempts = fields.Integer(string='Failed Final Syncs', readonly=True, copy=False)
    verify_error = fields.Char(string='Last Sync Error', readonly=True, copy=False)
    outer_all_ids = fields.One2many('mes.production.outer', 'report_id', string='Outers')
    shipper_count = fields.Integer(string='Shipper Count', compute='_compute_verify_counts')
    outer_count = fields.Integer(string='Outers Packed', compute='_compute_verify_counts')
    qc_count = fields.Integer(string='QC Check Count', compute='_compute_verify_counts')

    def init(self):
        self.env.cr.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS mes_production_report_verify_job_uniq "
            "ON mes_production_report (company_id, verify_job_id) WHERE verify_job_id IS NOT NULL AND verify_job_id != 0")

    @api.depends('verify_qc_form')
    def _compute_consumer_pack(self):
        for report in self:
            report.consumer_pack = CONSUMER_PACK_FORM.lower() in (report.verify_qc_form or '').lower()

    @api.depends('product_id', 'consumer_pack', 'verify_units_per_outer', 'verify_product_name', 'verify_mapping_id.cones_per_outer',
                 'verify_mapping_id.cones_per_pack')
    def _compute_cones_per_outer(self):
        for report in self:
            units = report.verify_units_per_outer
            if report.verify_mapping_id.cones_per_outer:
                report.cones_per_outer = report.verify_mapping_id.cones_per_outer
            elif units and report.consumer_pack:
                report.cones_per_outer = units * (report.verify_mapping_id.cones_per_pack or report._pack_cones())
            else:
                report.cones_per_outer = units

    def _pack_cones(self):
        attribute = self.company_id.verify_cones_attribute_id
        if attribute and self.product_id:
            values = self.product_id.product_template_attribute_value_ids.filtered(
                lambda value: value.attribute_id == attribute)
            match = re.search(r'\d+', values[:1].name or '')
            if match:
                return int(match.group())
        match = PACK_SIZE_PATTERN.search(self.verify_product_name or '')
        return int(match.group(1)) if match else 0

    def _recompute_cones(self):
        self.env.add_to_compute(self._fields['cones_per_outer'], self)
        self.flush_recordset(['cones_per_outer'])

    @api.depends('cones_per_outer', 'verify_planned_outers', 'outer_all_ids.verify_missing',
                 'qc_ids.total_rejected')
    def _compute_cone_totals(self):
        for report in self:
            packed = len(report.outer_all_ids.filtered(lambda outer: not outer.verify_missing))
            report.planned_cones = report.verify_planned_outers * report.cones_per_outer
            report.packed_cones = packed * report.cones_per_outer
            report.remaining_cones = max(report.planned_cones - report.packed_cones, 0.0)
            report.qc_rejected_total = sum(report.qc_ids.mapped('total_rejected'))

    @api.depends('shipper_ids', 'outer_all_ids', 'qc_ids')
    def _compute_verify_counts(self):
        for report in self:
            report.shipper_count = len(report.shipper_ids)
            report.outer_count = len(report.outer_all_ids)
            report.qc_count = len(report.qc_ids)

    def write(self, vals):
        if not self.env.context.get(SYNC_CONTEXT):
            if 'product_id' in vals and any(report.verify_job_id for report in self):
                vals = dict(vals, product_origin='manual')
            if 'shift_id' in vals:
                vals = dict(vals, shift_from_verify=False)
        return super().write(vals)

    def _verify_job(self):
        self.ensure_one()
        return VerifyJob(
            parent_job_id=self.verify_job_id,
            batch=self.batch or '',
            outer_job_id=self.verify_outer_job_id,
            outer_matrix_id=self.verify_outer_matrix_id,
            shipper_job_id=self.verify_shipper_job_id,
            shipper_matrix_id=self.verify_shipper_matrix_id,
        )

    def action_verify_snapshot(self):
        self.ensure_one()
        Sync = self.env['mes.verify.sync']
        Sync._run_interactive(self.company_id, lambda source: Sync._snapshot(self, source))
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    def action_verify_reconciliation(self):
        self.ensure_one()
        Sync = self.env['mes.verify.sync']
        Sync._run_interactive(self.company_id, lambda source: Sync._reconcile(self, source))
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    def action_verify_restore_product(self):
        for report in self.filtered('verify_line_id'):
            mapping = self.env['mes.verify.product'].sudo().search([
                ('company_id', '=', report.company_id.id),
                ('name', '=', report.verify_product_name),
            ], limit=1)
            report.with_context(**{SYNC_CONTEXT: True}).write({
                'product_id': mapping.product_id.id or False,
                'product_origin': 'verify',
            })


class MesShipper(models.Model):
    _inherit = 'mes.production.shipper'

    number = fields.Integer(string='No.', readonly=True)
    from_verify = fields.Boolean(string='From VerifySystem', readonly=True)
    scanned_at = fields.Datetime(string='Packed At', readonly=True)
    scanned_at_is_receipt = fields.Boolean(
        string='Time Of Receipt', readonly=True,
        help="Verify sent no time for this shipper; the time is when Odoo first received it.")
    verify_missing = fields.Boolean(string='Not In Last Snapshot', readonly=True)
    raw_data = fields.Text(string='Verify Row', readonly=True)
    outer_count = fields.Integer(string='Outer Count', compute='_compute_outer_stats')
    qc_outer_count = fields.Integer(string='Outers With QC', compute='_compute_outer_stats')

    @api.depends('outer_ids', 'outer_ids.has_qc')
    def _compute_outer_stats(self):
        for shipper in self:
            shipper.outer_count = len(shipper.outer_ids)
            shipper.qc_outer_count = len(shipper.outer_ids.filtered('has_qc'))


class MesOuter(models.Model):
    _inherit = 'mes.production.outer'
    _order = 'scanned_at desc, id desc'

    report_id = fields.Many2one('mes.production.report', string='Report', index=True, ondelete='cascade')
    number = fields.Char(string='No.', readonly=True)
    from_verify = fields.Boolean(string='From VerifySystem', readonly=True)
    scanned_at = fields.Datetime(string='Packed At', readonly=True)
    scanned_at_is_receipt = fields.Boolean(string='Time Of Receipt', readonly=True,
                                           help="Verify sent no time for this outer; the time is when Odoo "
                                                "first received it.")
    verify_missing = fields.Boolean(string='Not In Last Snapshot', readonly=True)
    raw_data = fields.Text(string='Verify Row', readonly=True)
    qc_id = fields.Many2one('mes.production.qc', string='QC Check', readonly=True, ondelete='set null')
    has_qc = fields.Boolean(string='QC Checked', readonly=True, index=True)
    qc_status = fields.Char(related='qc_id.verify_status', string='QC Status')
    qc_time = fields.Datetime(related='qc_id.check_time', string='QC At')
    qc_found = fields.Integer(related='qc_id.total_found', string='Found')
    qc_rejected = fields.Integer(related='qc_id.total_rejected', string='Rejected')
    qc_details_state = fields.Selection(related='qc_id.details_state', string='QC Details')

    @api.model_create_multi
    def create(self, vals_list):
        Shipper = self.env['mes.production.shipper']
        for vals in vals_list:
            if not vals.get('report_id') and vals.get('shipper_id'):
                vals['report_id'] = Shipper.browse(vals['shipper_id']).report_id.id
        return super().create(vals_list)

    def action_open_qc(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _("QC Check Of Outer %s", self.name),
            'res_model': 'mes.production.qc',
            'res_id': self.qc_id.id,
            'view_mode': 'form',
            'target': 'new',
        }


class MesQC(models.Model):
    _inherit = 'mes.production.qc'
    _order = 'check_time desc, id desc'

    outer_id = fields.Many2one('mes.production.outer', string='Outer', readonly=True, ondelete='cascade',
                               index=True)
    outer_serial = fields.Char(related='outer_id.name', string='Outer Serial')
    shipper_id = fields.Many2one(related='outer_id.shipper_id', string='Shipper')
    check_time_is_receipt = fields.Boolean(string='Time Of Receipt', readonly=True,
                                           help="Verify sent no QC time; the time is when Odoo first saw the "
                                                "check.")
    verify_status = fields.Char(string='QC Status', readonly=True,
                                help="The status Verify shows for this outer in the job list.")
    form_status = fields.Char(string='QC Form Status', readonly=True)
    verify_operator = fields.Char(string='Verify Inspector', readonly=True)
    form_time = fields.Datetime(string='QC Form Time', readonly=True,
                                help="The time written on the Verify QC form. It can differ from the QC time "
                                     "in the job list.")
    total_found = fields.Integer(string='Found', readonly=True)
    total_rejected = fields.Integer(string='Rejected', readonly=True)
    details_state = fields.Selection(DETAIL_STATES, string='Defect Details', readonly=True)
    details_attempts = fields.Integer(string='Failed Detail Loads', readonly=True)
    details_error = fields.Char(string='Detail Error', readonly=True)

    def action_verify_load_details(self):
        self.ensure_one()
        Sync = self.env['mes.verify.sync']
        Sync._run_interactive(self.report_id.company_id, lambda source: Sync._load_qc(self, source))
        return {'type': 'ir.actions.client', 'tag': 'reload'}


class MesQCDefect(models.Model):
    _inherit = 'mes.production.qc.defect'

    verify_code = fields.Char(string='Verify Form Code', readonly=True, index=True,
                              help="The defect name on the Verify QC form. The line is linked to the Defect Type "
                                   "that has the same Verify Form Code.")
    found = fields.Integer(string='Found')
    rejected = fields.Integer(string='Rejected')
    severity = fields.Selection(related='defect_id.severity', string='Severity')
