from markupsafe import Markup

from odoo import models, fields, _
from odoo.exceptions import UserError


class MesInsightAsk(models.TransientModel):
    _name = 'mes.insight.ask'
    _description = 'Ask About Production'

    question = fields.Text(string='Question', required=True)
    answer_html = fields.Html(string='Answer', readonly=True, sanitize=False)
    warning = fields.Text(string='Check Notes', readonly=True)
    llm_run_id = fields.Many2one('mes.llm.run', string='AI Call', readonly=True)

    def action_ask(self):
        self.ensure_one()
        assistant = self.env['mes.insight.assistant']
        user = self.env.user
        if not assistant._allowed(user):
            raise UserError(assistant._no_access_text())
        if not self.env['mes.llm.run']._configured(user.company_id):
            raise UserError(_("Connect an AI provider in the MES settings first."))
        text, run, note = assistant.sudo()._answer(user, self.question)
        if not text:
            raise UserError(note or assistant._failed_text())
        paragraphs = [self.env['mes.shift.digest']._linked(part) for part in text.split('\n') if part.strip()]
        self.write({
            'answer_html': Markup('').join(Markup('<p>%s</p>') % paragraph for paragraph in paragraphs),
            'warning': note or False,
            'llm_run_id': run.id if run else False,
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }
