import json

from odoo import _, fields, models
from odoo.exceptions import UserError

from ..tools.verify_source import VerifyJob


class MesVerifyLine(models.Model):
    _name = 'mes.verify.line'
    _description = 'VerifySystem Production Line'
    _order = 'name'

    name = fields.Char(string='Verify Line', required=True, readonly=True)
    verify_line_id = fields.Char(string='Verify Line ID', required=True, readonly=True, index=True)
    company_id = fields.Many2one('res.company', string='Company', required=True, readonly=True,
                                 default=lambda self: self.env.company)
    workcenter_id = fields.Many2one('mrp.workcenter', string='Machine', readonly=True,
                                    help="The machine whose Verify Line ID equals this line's ID or name.")
    seen_at = fields.Datetime(string='Seen In Active Jobs', readonly=True)

    job_id = fields.Integer(string='Verify Job', readonly=True)
    outer_job_id = fields.Integer(string='Outer Step Job', readonly=True)
    outer_matrix_id = fields.Integer(string='Outer Step Matrix', readonly=True)
    shipper_job_id = fields.Integer(string='Shipper Step Job', readonly=True)
    shipper_matrix_id = fields.Integer(string='Shipper Step Matrix', readonly=True)
    order_number = fields.Char(string='Order', readonly=True)
    batch = fields.Char(string='Batch', readonly=True)
    job_changed_at = fields.Datetime(string='Job Since', readonly=True)
    job_time_is_receipt = fields.Boolean(string='Job Time Is Time Of Receipt', readonly=True)

    verify_product_name = fields.Char(string='Verify Product', readonly=True)
    verify_product_code = fields.Char(string='Verify Product ID', readonly=True)
    shipper_product_name = fields.Char(string='Verify Shipper Product', readonly=True)
    mapping_id = fields.Many2one('mes.verify.product', string='Product Mapping', readonly=True)
    product_id = fields.Many2one(related='mapping_id.product_id', string='Odoo Product')
    product_changed_at = fields.Datetime(string='Product Since', readonly=True)
    product_time_is_receipt = fields.Boolean(string='Product Time Is Time Of Receipt', readonly=True)
    override_pending = fields.Boolean(
        string='Product Change Waiting', readonly=True,
        help="Verify changed the product, but the correction is not made yet: the Verify product is not mapped "
             "or the line has no machine.")
    override_id = fields.Many2one('mes.product.override', string='Last Correction From Verify', readonly=True)

    report_id = fields.Many2one('mes.production.report', string='Packing Report', readonly=True)

    last_shipper_serial = fields.Char(string='Last Shipper', readonly=True)
    last_shipper_number = fields.Char(string='Last Shipper No.', readonly=True)
    last_shipper_at = fields.Datetime(string='Last Shipper At', readonly=True)
    last_shipper_is_receipt = fields.Boolean(string='Shipper Time Is Time Of Receipt', readonly=True)
    last_outer_serial = fields.Char(string='Last Outer', readonly=True)
    last_outer_at = fields.Datetime(string='Last Outer At', readonly=True)
    last_outer_is_receipt = fields.Boolean(string='Outer Time Is Time Of Receipt', readonly=True)
    last_qc_id = fields.Many2one('mes.production.qc', string='Last QC Check', readonly=True)
    last_qc_outer_serial = fields.Char(string='Last QC Outer', readonly=True)
    last_qc_at = fields.Datetime(string='Last QC At', readonly=True)
    last_qc_is_receipt = fields.Boolean(string='QC Time Is Time Of Receipt', readonly=True)
    last_qc_status = fields.Char(string='Last QC Status', readonly=True)
    last_qc_found = fields.Integer(related='last_qc_id.total_found', string='Last QC Found')
    last_qc_rejected = fields.Integer(related='last_qc_id.total_rejected', string='Last QC Rejected')

    snapshot_at = fields.Datetime(string='Last Job Snapshot', readonly=True)
    snapshot_tried_at = fields.Datetime(string='Last Snapshot Attempt', readonly=True)
    snapshot_seconds = fields.Float(string='Snapshot Took (s)', digits=(16, 1), readonly=True)
    error = fields.Char(string='Last Error', readonly=True)

    _sql_constraints = [
        ('company_line_uniq', 'unique(company_id, verify_line_id)', 'This Verify line is already listed.'),
    ]

    def _verify_job(self):
        self.ensure_one()
        return VerifyJob(
            parent_job_id=self.job_id,
            line_id=self.verify_line_id,
            line_name=self.name,
            batch=self.batch or '',
            outer_job_id=self.outer_job_id,
            outer_matrix_id=self.outer_matrix_id,
            shipper_job_id=self.shipper_job_id,
            shipper_matrix_id=self.shipper_matrix_id,
        )

    def action_snapshot_now(self):
        self.ensure_one()
        if not self.report_id:
            raise UserError(_("This line has no packing report yet. Set the Verify Line ID on its machine."))
        self.env['mes.verify.sync']._run_interactive(
            self.company_id, lambda source: self.env['mes.verify.sync']._snapshot(self.report_id, source))
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    def action_download_raw(self):
        self.ensure_one()
        Sync = self.env['mes.verify.sync']
        received = fields.Datetime.now()

        def dump(source):
            stamp = received.strftime('%Y%m%d_%H%M%S')
            files = [(f'verify_active_jobs_{stamp}.json', source.raw_active_jobs())]
            if self.job_id:
                files.append((f'verify_job_{self.job_id}_{stamp}.json', source.raw_job_snapshot(self._verify_job())))
            return [self.env['ir.attachment'].create({
                'name': name,
                'res_model': self._name,
                'res_id': self.id,
                'mimetype': 'application/json',
                'raw': json.dumps(content, ensure_ascii=False, indent=1).encode(),
            }).id for name, content in files]

        attachment_ids = Sync._run_interactive(self.company_id, dump)
        return {
            'type': 'ir.actions.act_window',
            'name': _("Raw Verify Data"),
            'res_model': 'ir.attachment',
            'view_mode': 'tree,form',
            'domain': [('id', 'in', attachment_ids)],
        }
