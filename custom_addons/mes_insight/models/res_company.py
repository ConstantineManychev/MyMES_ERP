from odoo import models, fields

PROVIDERS = [
    ('none', 'Not Connected'),
    ('anthropic', 'Claude (Anthropic)'),
    ('openai', 'ChatGPT (OpenAI)'),
    ('gemini', 'Gemini (Google)'),
    ('moonshot', 'Kimi (Moonshot)'),
    ('deepseek', 'DeepSeek'),
    ('nvidia', 'NVIDIA Build'),
    ('custom', 'Other OpenAI-Compatible API'),
]


class ResCompany(models.Model):
    _inherit = 'res.company'

    mes_insight_provider = fields.Selection(PROVIDERS, string='AI Provider', default='none', required=True)
    mes_insight_api_key = fields.Char(string='AI API Key', groups='base.group_system')
    mes_insight_model_id = fields.Many2one(
        'mes.llm.model', string='AI Model',
        domain="[('provider', '=', mes_insight_provider)]",
        help="Press Load Models after entering the key to see the models your account can use.")
    mes_insight_model = fields.Char(
        string='Model Name', help="Filled from the chosen model. Type a name only when the provider does not list "
                                  "its models.")
    mes_insight_base_url = fields.Char(
        string='AI API Address',
        help="Leave empty for the provider's public API. Set it for a proxy, Azure or a model server "
             "inside the company network.")
    mes_insight_timeout = fields.Integer(string='AI Timeout (s)', default=90)
    mes_insight_chat_token_budget = fields.Integer(
        string='Chat Token Budget Per Question', default=120000,
        help="When the input tokens of one question pass this amount, the model has to answer with the data "
             "it already has. 0 means no limit.")
    mes_insight_rpm = fields.Integer(
        string='AI Requests Per Minute', default=0,
        help="The most requests sent to the AI provider in one minute, by all users and jobs together. Every "
             "round of a chat answer is one request. Requests over the limit wait for a free slot. 0 means no "
             "limit. NVIDIA Build allows 40.")
    mes_insight_calls_per_run = fields.Integer(
        string='AI Calls Per Run', default=40,
        help="The most texts sent for extraction in one hourly run; the rest wait for the next run.")
    mes_insight_close_shifts = fields.Integer(
        string='Shifts In Norm To Close An Episode', default=3,
        help="A problem counts as solved when its metric stays normal for this many shifts in a row "
             "in which the machine ran.")
    mes_insight_durable_days = fields.Integer(
        string='Days Without Return For A Durable Fix', default=14,
        help="Counted in days on which the machine ran.")
    mes_insight_effect_shifts = fields.Integer(
        string='Shifts Compared Before And After A Fix', default=3)
    mes_insight_link_hours = fields.Integer(
        string='Hours After An Episode For Linking Fixes', default=24,
        help="A repair done up to this long after a problem ended is still linked to it.")
    mes_insight_routine_per_hour = fields.Float(
        string='Routine Stops Count From (per run hour)', default=2.0,
        help="Stop reasons marked Routine, such as cleaning, are judged only when they happen at least this often "
             "per run hour.")
    mes_insight_operator_days = fields.Integer(string='Operator Comparison Period (days)', default=30)
    mes_insight_operator_hours = fields.Float(
        string='Minimum Operator Run Hours', default=8.0,
        help="Operators with less run time on a machine are not compared on it.")
    mes_insight_operator_stops = fields.Integer(
        string='Minimum Stops Per Reason', default=5,
        help="A reason is compared between operators only when both sides had at least this many stops.")

    mes_insight_last_run = fields.Datetime(string='Last Insight Run', readonly=True)
    mes_insight_last_error = fields.Text(string='Last Insight Run Errors', readonly=True)
    mes_insight_replay_state = fields.Selection([
        ('none', 'Not Started'),
        ('requested', 'Waiting For The Next Run'),
        ('running', 'Running'),
        ('done', 'Finished'),
    ], string='Replay', default='none', readonly=True)
    mes_insight_replay_from = fields.Datetime(string='Replay From', readonly=True)
    mes_insight_replay_reviewed = fields.Text(string='Reviewed Links To Restore', readonly=True)
    mes_insight_replay_lost = fields.Integer(string='Reviewed Links Without Occurrence', readonly=True)
    mes_insight_replay_finished = fields.Datetime(string='Replay Finished', readonly=True)

    def _mes_insight_model_name(self):
        self.ensure_one()
        return self.mes_insight_model_id.name or self.mes_insight_model or ''
