import hashlib
import json
import logging
import re
import time

from odoo import models, fields, api, _
from odoo.exceptions import UserError

from ..tools.pseudonym import Pseudonymizer, vocabulary_words
from ..tools.llm_client import LlmError, call_structured, get_json, list_models, output_limit, post_json, run_tools

_logger = logging.getLogger(__name__)

MAX_TOKENS = 8000
CHAT_MAX_TOKENS = 12000
THROTTLE_LOCK = 7317
MAX_THROTTLE_WAIT = 180
TEST_WAIT = 10


def canonical(payload):
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)


class MesLlmRun(models.Model):
    _name = 'mes.llm.run'
    _description = 'AI Call'
    _order = 'id desc'

    purpose = fields.Selection([
        ('test', 'Connection Test'),
        ('extract', 'Fix Extraction'),
        ('digest', 'Report'),
        ('ask', 'Question'),
        ('chat', 'Chat'),
        ('models', 'Model List'),
    ], string='Purpose', required=True, index=True)
    state = fields.Selection([
        ('done', 'Done'),
        ('invalid', 'Rejected By Check'),
        ('error', 'Failed'),
    ], string='Result', required=True, default='done', index=True)
    company_id = fields.Many2one('res.company', string='Company', index=True)
    provider = fields.Char(string='Provider', readonly=True)
    model = fields.Char(string='Model', readonly=True)
    prompt_version = fields.Char(string='Prompt Version', readonly=True)
    input_hash = fields.Char(string='Input Hash', index=True, readonly=True)
    input_json = fields.Text(string='Input', readonly=True)
    output_json = fields.Text(string='Answer', readonly=True)
    validation = fields.Text(string='Check Result', readonly=True)
    error = fields.Text(string='Error', readonly=True)
    input_tokens = fields.Integer(string='Input Tokens', readonly=True)
    output_tokens = fields.Integer(string='Output Tokens', readonly=True)
    duration = fields.Float(string='Duration (s)', readonly=True, group_operator='avg')
    res_model = fields.Char(string='Source Model', readonly=True)
    res_id = fields.Integer(string='Source ID', readonly=True)

    @api.depends('purpose', 'create_date')
    def _compute_display_name(self):
        purposes = dict(self._fields['purpose']._description_selection(self.env))
        for run in self:
            run.display_name = '%s %s' % (purposes.get(run.purpose, ''), fields.Datetime.to_string(run.create_date) or '')

    @api.model
    def _configured(self, company=None):
        company = (company or self.env.company).sudo()
        return company.mes_insight_provider != 'none' and bool(company.mes_insight_api_key) \
            and bool(company._mes_insight_model_name())

    @api.model
    def _pseudonymizer(self, company):
        employees = self.env['hr.employee'].sudo().with_context(active_test=False).search(
            [('company_id', 'in', (company.id, False))])
        names = self.env['mes.event'].sudo().with_context(active_test=False).search([]).mapped('name')
        names += self.env['mes.counts'].sudo().with_context(active_test=False).search([]).mapped('name')
        names += self.env['mrp.workcenter'].sudo().with_context(active_test=False).search([]).mapped('name')
        return Pseudonymizer([(employee.id, employee.name) for employee in employees], vocabulary_words(names))

    @api.model
    def _reveal(self, text):
        codes = {int(code) for code in re.findall(r'\[E(\d+)\]', text or '')}
        if not codes:
            return text
        names = {employee.id: employee.name for employee in
                 self.env['hr.employee'].sudo().with_context(active_test=False).browse(codes).exists()}
        return re.sub(r'\[E(\d+)\]', lambda match: names.get(int(match.group(1)), match.group(0)), text)

    def _post(self, url, headers, body, timeout):
        return post_json(url, headers, body, timeout)

    def _get(self, url, headers, timeout):
        return get_json(url, headers, timeout)

    @api.model
    def _throttle(self, company, max_wait=None):
        max_wait = MAX_THROTTLE_WAIT if max_wait is None else max_wait
        limit = company.sudo().mes_insight_rpm
        if not limit or limit <= 0:
            return
        waited = 0.0
        while True:
            with self.env.registry.cursor() as cr:
                cr.execute("SELECT pg_advisory_xact_lock(%s, %s)", [THROTTLE_LOCK, company.id])
                cr.execute("DELETE FROM mes_llm_slot WHERE at < (now() at time zone 'UTC') - interval '2 minutes'")
                cr.execute("""SELECT EXTRACT(EPOCH FROM at + interval '1 minute' - (now() at time zone 'UTC'))
                                FROM mes_llm_slot
                               WHERE company_id = %s AND at > (now() at time zone 'UTC') - interval '1 minute'
                               ORDER BY at""", [company.id])
                free_in = [float(row[0]) for row in cr.fetchall()]
                if len(free_in) < limit:
                    cr.execute("INSERT INTO mes_llm_slot (company_id, at) VALUES (%s, now() at time zone 'UTC')",
                               [company.id])
                    return
                wait = max(0.2, free_in[len(free_in) - limit])
            if waited + wait > max_wait:
                raise LlmError('All %s AI requests of the last minute are used; try again in a minute' % limit)
            time.sleep(wait)
            waited += wait

    @api.model
    def _sender(self, company, method='post', max_wait=None):
        send = self._post if method == 'post' else self._get

        def throttled(*arguments):
            self._throttle(company, max_wait)
            return send(*arguments)
        return throttled

    @api.model
    def _chat(self, system, history, tools, execute, company=None, record=None, prompt_version='1'):
        company = (company or self.env.company).sudo()
        pseudonymizer = self._pseudonymizer(company)
        history = pseudonymizer.data(history)
        raw_execute = execute

        def execute(name, arguments):
            return pseudonymizer.data(raw_execute(name, arguments))

        values = {
            'purpose': 'chat',
            'company_id': company.id,
            'provider': company.mes_insight_provider,
            'model': company._mes_insight_model_name(),
            'prompt_version': prompt_version,
            'input_json': canonical(history),
            'res_model': record._name if record else False,
            'res_id': record.id if record else 0,
        }
        if not self._configured(company):
            return '', self.sudo().create(dict(values, state='error', error=_("The AI provider is not set up.")))
        started = time.monotonic()
        try:
            text, trace, tokens_in, tokens_out, truncated = run_tools(
                company.mes_insight_provider, company.mes_insight_base_url, company.mes_insight_api_key,
                values['model'], system, history, tools, execute,
                output_limit(company.mes_insight_provider, CHAT_MAX_TOKENS), company.mes_insight_timeout or 90,
                transport=self._sender(company), token_budget=company.mes_insight_chat_token_budget or None)
        except LlmError as error:
            _logger.warning("AI chat failed: %s", error)
            return '', self.sudo().create(dict(values, state='error', error=str(error),
                                               duration=time.monotonic() - started))
        run = self.sudo().create(dict(values, output_json=canonical({'answer': text, 'tools': trace,
                                                                     'truncated': truncated}),
                                      input_tokens=tokens_in, output_tokens=tokens_out,
                                      duration=time.monotonic() - started))
        return text, run

    @api.model
    def _call(self, purpose, system, payload, schema, company=None, prompt_version='1', record=None,
              use_cache=True, timeout=None, max_tokens=None):
        company = (company or self.env.company).sudo()
        user_text = canonical(self._pseudonymizer(company).data(payload))
        model_name = company._mes_insight_model_name()
        digest = hashlib.sha256('\n'.join([purpose, prompt_version, model_name, system, user_text,
                                           canonical(schema)]).encode()).hexdigest()
        if use_cache:
            cached = self.sudo().search([('input_hash', '=', digest), ('state', '=', 'done')], limit=1)
            if cached:
                return json.loads(cached.output_json), cached
        values = {
            'purpose': purpose,
            'company_id': company.id,
            'provider': company.mes_insight_provider,
            'model': model_name,
            'prompt_version': prompt_version,
            'input_hash': digest,
            'input_json': user_text,
            'res_model': record._name if record else False,
            'res_id': record.id if record else 0,
        }
        if not self._configured(company):
            return {}, self.sudo().create(dict(values, state='error', error=_("The AI provider is not set up.")))
        started = time.monotonic()
        try:
            result, tokens_in, tokens_out = call_structured(
                company.mes_insight_provider, company.mes_insight_base_url, company.mes_insight_api_key,
                model_name, system, user_text, schema,
                output_limit(company.mes_insight_provider, max_tokens or MAX_TOKENS),
                timeout or company.mes_insight_timeout or 90,
                transport=self._sender(company, max_wait=TEST_WAIT if purpose == 'test' else None))
        except LlmError as error:
            _logger.warning("AI call %s failed: %s", purpose, error)
            return {}, self.sudo().create(dict(values, state='error', error=str(error),
                                               duration=time.monotonic() - started))
        run = self.sudo().create(dict(values, output_json=canonical(result), input_tokens=tokens_in,
                                      output_tokens=tokens_out, duration=time.monotonic() - started))
        return result, run

    def _reject(self, reason):
        self.sudo().write({'state': 'invalid', 'validation': reason})


class MesLlmSlot(models.Model):
    _name = 'mes.llm.slot'
    _description = 'AI Request Sent In The Last Minute'
    _log_access = False

    company_id = fields.Integer(index=True)
    at = fields.Datetime(index=True)


class MesLlmModel(models.Model):
    _name = 'mes.llm.model'
    _description = 'AI Model Available To The Account'
    _order = 'provider, name'
    _rec_name = 'label'

    name = fields.Char(string='Model ID', required=True)
    label = fields.Char(string='Model', required=True)
    provider = fields.Char(string='Provider', required=True, index=True)
    company_id = fields.Many2one('res.company', string='Company', required=True, index=True, ondelete='cascade')
    active = fields.Boolean(default=True)

    @api.model
    def _load(self, company):
        company = company.sudo()
        if company.mes_insight_provider == 'none' or not company.mes_insight_api_key:
            raise UserError(_("Choose the AI provider and enter the API key first."))
        try:
            found = list_models(company.mes_insight_provider, company.mes_insight_base_url,
                                company.mes_insight_api_key, company.mes_insight_timeout or 90,
                                fetch=self.env['mes.llm.run']._sender(company, 'get'))
        except LlmError as error:
            raise UserError(_("The model list could not be loaded: %s", error)) from error
        Model = self.sudo().with_context(active_test=False)
        existing = {model.name: model for model in Model.search([
            ('company_id', '=', company.id), ('provider', '=', company.mes_insight_provider)])}
        seen = set()
        for model_id, label in found:
            seen.add(model_id)
            if model_id in existing:
                existing[model_id].write({'label': label, 'active': True})
            else:
                Model.create({'name': model_id, 'label': label, 'company_id': company.id,
                              'provider': company.mes_insight_provider})
        for model_id, model in existing.items():
            if model_id not in seen:
                model.active = False
        return len(seen)
