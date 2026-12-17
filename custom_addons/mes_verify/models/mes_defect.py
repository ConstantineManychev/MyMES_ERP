import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

CONSUMER_PACK_FORM_CODES = (
    'BlurredQR', 'BottomMissing', 'ConicalContamination', 'ConicalMisalignment', 'CriticalBottomOpen',
    'CriticalSideOpen', 'DamagedConicalPack', 'DamagedTray', 'ExcessGlue', 'MissingFoil',
    'MissingQR', 'MissingStraws', 'Overhang', 'PrintRegister', 'QRPosition', 'TearOnBottom',
)
SAME_DEFECT_CODES = {
    'MissingCones': 'MajorMissingCones',
}
FIRST_ADDED_SEQUENCE = 910
WORD_BREAK = re.compile(r'(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')
CODE_SEPARATOR = re.compile(r'[\s,;]+')


def readable_code(code):
    return WORD_BREAK.sub(' ', code)


def split_codes(text):
    return [code for code in CODE_SEPARATOR.split(text or '') if code]


SEVERITIES = [
    ('critical', 'Critical'),
    ('major', 'Major'),
    ('minor', 'Minor'),
    ('other', 'Other Waste'),
]


class MesDefect(models.Model):
    _inherit = 'mes.defect'

    verify_id = fields.Char(string='Verify ID', index=True,
                            help="The defect's ID in VerifySystem, once it is known.")
    verify_code = fields.Char(string='Verify Form Code', index=True,
                              help="The defect key on the Verify QC form, for example CrushedCones from "
                                   "txtCrushedCones_Found. QC lines from Verify are linked by this code.")
    verify_alias_codes = fields.Char(
        string='Same Defect On Other Forms',
        help="Keys of the same defect on other Verify QC forms, separated by commas. For example MissingCones on "
             "the consumer pack form is the same defect as MajorMissingCones on the bulk form. QC lines with these "
             "keys are linked to this defect type.")
    severity = fields.Selection(SEVERITIES, string='Severity')

    _sql_constraints = [
        ('verify_code_uniq', 'unique(verify_code)', 'Another Defect Type already has this Verify Form Code.'),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        defects = super().create(vals_list)
        defects._link_verify_lines()
        return defects

    def write(self, vals):
        result = super().write(vals)
        if 'verify_code' in vals or 'verify_alias_codes' in vals:
            self._link_verify_lines()
        return result

    def _verify_codes(self):
        self.ensure_one()
        return ([self.verify_code] if self.verify_code else []) + split_codes(self.verify_alias_codes)

    @api.constrains('verify_code', 'verify_alias_codes')
    def _check_verify_codes_unique(self):
        owners = {}
        coded = self.sudo().with_context(active_test=False).search(
            ['|', ('verify_code', '!=', False), ('verify_alias_codes', '!=', False)])
        for defect in coded:
            for code in defect._verify_codes():
                owners.setdefault(code, set()).add(defect)
        for defect in self:
            for code in defect._verify_codes():
                others = owners.get(code, set()) - {defect}
                if others:
                    raise ValidationError(_("The Verify key %(code)s is already used by %(defect)s.",
                                            code=code, defect=next(iter(others)).complete_name))

    @api.model
    def _by_verify_code(self, codes):
        codes = set(codes)
        coded = self.sudo().with_context(active_test=False).search(
            ['|', ('verify_code', 'in', list(codes)), ('verify_alias_codes', '!=', False)])
        found = {defect.verify_code: defect.id for defect in coded if defect.verify_code in codes}
        for defect in coded:
            for code in split_codes(defect.verify_alias_codes):
                if code in codes:
                    found.setdefault(code, defect.id)
        return found

    @api.model
    def _ensure_form_defects(self):
        Defect = self.sudo().with_context(active_test=False)
        known = set(Defect.search([('verify_code', 'in', list(CONSUMER_PACK_FORM_CODES))]).mapped('verify_code'))
        group = self.env.ref('mes_verify.qc_grp_not_classified', raise_if_not_found=False)
        missing = [code for code in CONSUMER_PACK_FORM_CODES if code not in known]
        added = Defect.create([{
            'name': readable_code(code),
            'code': code,
            'verify_code': code,
            'parent_id': group.id if group else False,
            'sequence': FIRST_ADDED_SEQUENCE + 10 * CONSUMER_PACK_FORM_CODES.index(code),
        } for code in missing])
        Defect._join_same_defect_codes()
        return added

    @api.model
    def _join_same_defect_codes(self):
        Defect = self.sudo().with_context(active_test=False)
        for alias, code in SAME_DEFECT_CODES.items():
            target = Defect.search([('verify_code', '=', code)], limit=1)
            if not target:
                continue
            duplicate = Defect.search([('verify_code', '=', alias)])
            if duplicate:
                duplicate.write({'verify_code': False})
                duplicate._merge_into(target)
            if alias not in split_codes(target.verify_alias_codes):
                target.verify_alias_codes = ', '.join(split_codes(target.verify_alias_codes) + [alias])

    def _merge_into(self, target):
        references = self.env['ir.model.fields'].sudo().search(
            [('relation', '=', 'mes.defect'), ('ttype', '=', 'many2one'), ('store', '=', True)])
        for reference in references:
            Model = self.env.get(reference.model)
            if Model is None or Model._abstract or reference.name not in Model._fields:
                continue
            Model.sudo().with_context(active_test=False).search(
                [(reference.name, 'in', self.ids)]).write({reference.name: target.id})
        self.unlink()

    def _link_verify_lines(self):
        Line = self.env['mes.production.qc.defect'].sudo()
        for defect in self:
            codes = defect._verify_codes()
            if codes:
                Line.search([('verify_code', 'in', codes), ('defect_id', '!=', defect.id)]).write(
                    {'defect_id': defect.id})
