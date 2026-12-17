from odoo import models, fields, api, _

NVIDIA_RPM = 40
TEST_SECONDS = 60
TEST_TOKENS = 1024


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    mes_insight_provider = fields.Selection(related='company_id.mes_insight_provider', readonly=False)
    mes_insight_api_key = fields.Char(related='company_id.mes_insight_api_key', readonly=False)
    mes_insight_model = fields.Char(related='company_id.mes_insight_model', readonly=False)
    mes_insight_model_id = fields.Many2one(related='company_id.mes_insight_model_id', readonly=False)
    mes_insight_base_url = fields.Char(related='company_id.mes_insight_base_url', readonly=False)
    mes_insight_timeout = fields.Integer(related='company_id.mes_insight_timeout', readonly=False)
    mes_insight_calls_per_run = fields.Integer(related='company_id.mes_insight_calls_per_run', readonly=False)
    mes_insight_chat_token_budget = fields.Integer(related='company_id.mes_insight_chat_token_budget', readonly=False)
    mes_insight_rpm = fields.Integer(related='company_id.mes_insight_rpm', readonly=False)
    mes_insight_close_shifts = fields.Integer(related='company_id.mes_insight_close_shifts', readonly=False)
    mes_insight_durable_days = fields.Integer(related='company_id.mes_insight_durable_days', readonly=False)
    mes_insight_effect_shifts = fields.Integer(related='company_id.mes_insight_effect_shifts', readonly=False)
    mes_insight_link_hours = fields.Integer(related='company_id.mes_insight_link_hours', readonly=False)
    mes_insight_routine_per_hour = fields.Float(related='company_id.mes_insight_routine_per_hour', readonly=False)
    mes_insight_operator_days = fields.Integer(related='company_id.mes_insight_operator_days', readonly=False)
    mes_insight_operator_hours = fields.Float(related='company_id.mes_insight_operator_hours', readonly=False)
    mes_insight_operator_stops = fields.Integer(related='company_id.mes_insight_operator_stops', readonly=False)
    mes_insight_last_run = fields.Datetime(related='company_id.mes_insight_last_run')
    mes_insight_last_error = fields.Text(related='company_id.mes_insight_last_error')
    mes_insight_replay_state = fields.Selection(related='company_id.mes_insight_replay_state')
    mes_insight_replay_lost = fields.Integer(related='company_id.mes_insight_replay_lost')
    mes_insight_replay_finished = fields.Datetime(related='company_id.mes_insight_replay_finished')
    mes_insight_assistant_default = fields.Boolean(
        string='Show MES Assistant By Default',
        help="When on, every MES technician and manager sees MES Assistant: the chat in Discuss and Ask About "
             "Production. When off, only users whose MES Assistant field is Shown see it. Users with Hidden never "
             "see it.")

    @api.model
    def get_values(self):
        values = super().get_values()
        values['mes_insight_assistant_default'] = self.env['res.users']._mes_assistant_default()
        return values

    def set_values(self):
        super().set_values()
        before = self.env['res.users']._mes_assistant_default()
        self.env['ir.config_parameter'].sudo().set_param(
            'mes_insight.assistant_default', 'True' if self.mes_insight_assistant_default else 'False')
        if before != self.mes_insight_assistant_default:
            self.env['res.users']._mes_sync_assistant_access_all()

    @api.onchange('mes_insight_model_id')
    def _onchange_mes_insight_model_id(self):
        if self.mes_insight_model_id:
            self.mes_insight_model = self.mes_insight_model_id.name

    @api.onchange('mes_insight_provider')
    def _onchange_mes_insight_provider(self):
        if self.mes_insight_model_id and self.mes_insight_model_id.provider != self.mes_insight_provider:
            self.mes_insight_model_id = False
            self.mes_insight_model = False
        if self.mes_insight_provider == 'nvidia' and not self.mes_insight_rpm:
            self.mes_insight_rpm = NVIDIA_RPM

    def action_mes_insight_load_models(self):
        self.ensure_one()
        self.execute()
        count = self.env['mes.llm.model']._load(self.company_id)
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'type': 'success', 'title': _("AI Models"),
                       'message': _("%s models are available. Pick one in the AI Model field.", count),
                       'next': {'type': 'ir.actions.client', 'tag': 'reload'}},
        }

    def action_mes_insight_test(self):
        self.ensure_one()
        result, run = self.env['mes.llm.run']._call(
            'test', "Answer with the single word OK in the field answer.", {'ping': 1},
            {'type': 'object', 'properties': {'answer': {'type': 'string'}}, 'required': ['answer']},
            company=self.company_id, use_cache=False,
            timeout=min(self.company_id.mes_insight_timeout or 90, TEST_SECONDS), max_tokens=TEST_TOKENS)
        ok = bool(result) and run.state == 'done'
        message = _("The AI answered in %(seconds)s s: %(answer)s", seconds=round(run.duration, 1),
                    answer=result.get('answer')) if ok else (run.error or _("No answer."))
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'type': 'success' if ok else 'danger', 'title': _("AI Connection"), 'message': message},
        }

    def action_mes_insight_rebuild(self):
        self.ensure_one()
        self.company_id.sudo().write({'mes_insight_replay_state': 'requested', 'mes_insight_replay_lost': 0,
                                      'mes_insight_replay_finished': False})
        cron = self.env.ref('mes_insight.ir_cron_mes_insight', raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {'type': 'success', 'title': _("Insights"),
                       'message': _("The replay of %s runs in the background and can take several minutes. "
                                    "Its state is shown here under Replay.", self.company_id.name),
                       'next': {'type': 'ir.actions.client', 'tag': 'reload'}},
        }
