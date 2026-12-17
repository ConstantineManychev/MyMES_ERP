import json
import logging
import re
from datetime import datetime, timedelta

import pytz
from markupsafe import Markup, escape

from odoo import models, fields, api, _
from odoo.tools import html2plaintext

from ..tools.insight_math import collect_numbers, unknown_numbers

_logger = logging.getLogger(__name__)

CHAT_PROMPT_VERSION = '8'
HISTORY_TURNS = 3
HISTORY_QUESTION_CHARS = 1000
HISTORY_ANSWER_CHARS = 1500
MAX_LIST = 40
STALE_MINUTES = 15
BRIEFING_WORSE = 3
BRIEFING_BETTER = 3
BRIEFING_EPISODES = 15
CONTEXT_MACHINES = 3
CHAT_SYSTEM = (
    "You are MES Assistant inside Odoo at a cone factory. You answer questions of managers and technicians "
    "about machines, stops, waste, recurring problems, fixes, maintenance tasks and, when the tools allow it, "
    "operators. Every question comes with a briefing the MES prepared just now: per machine the biggest changes "
    "of the last 24 hours (the running shift included) against the 7 days before, each with a severity (how many "
    "times the MES anomaly limit the change is), the rate per shift, the operators of each shift when you may "
    "see them, when a stop was last seen and whether it is still happening; the machine totals (all stops per run "
    "hour and the yield, now against the usual level); long_running problems, which are big now and were big over "
    "the 7 days before too, so they never show as a change; and the problems that are still open. "
    "Mention a machine whose total stops or yield changed notably even when no single reason stands out, and "
    "report long_running problems as ongoing problems with what is being done about them. "
    "Stops are judged by how often they happen per run hour, not by their duration. Routine events such as "
    "bobbin changes, production start or cleaning are left out by the MES unless they become frequent; never "
    "present them as problems. "
    "How to answer what changed or what is wrong: pick the few things that matter most on the whole floor, "
    "highest severity first and still happening before stopped, at most five, and write each in one or two "
    "sentences of plain words: what is wrong, on which machine, since when or in which shift and with which "
    "operator when that explains it, whether it is still going on or stopped and when, and what was done about it "
    "when a task says so. Then say in two or three sentences what improved, the same way, and mention when an "
    "improvement holds everywhere except one shift. Write conclusions, not data: use a number only when it carries "
    "the point, for example three times as often as usual or stopped at 08:30, at most one or two per item, and "
    "never list rates, percentages or problem refs one after another. "
    "The briefing holds only changes and open problems, never tasks, repairs or what people did. When the "
    "question names machines, their tasks of the last days with descriptions, comments and the fixes read from "
    "them come with it; use them for questions about repairs and their result, and call tasks for older or "
    "fuller ones. Before you say that something is not in the data, call the tool that holds it. "
    "Pick the tool that answers the question in one call and pass several machines at once, for example "
    "machine \"M4, M6\": a question about a shift or a day of a machine goes to shift_details (pass wheel or "
    "text to narrow it); a question about what was done, how a problem was fixed or what a task says goes to "
    "tasks, which returns the task description, comments and technician work; quote what was actually done "
    "from them, in short, with the task ref. What a task says about the result, for example that the yield went "
    "from 80 to 93 percent, is the claim of the person who wrote it: compare it with data_around_the_work, the "
    "shifts before and after the work (yield, stops per run hour, waste of the wheels the task names). Say that it "
    "is confirmed when the data show it, that it is claimed but not confirmed when they do not, and that it cannot "
    "be checked yet when no shift after the work has run. Never repeat such a claim as a fact. A task can name another machine in its title or text than its "
    "asset; when machine_mismatch is set, say so. Use trend only for one reason over several days, "
    "problem_history for the earlier occurrences of a detected problem and its fixes. Never call the same tool "
    "with the same arguments twice and never search with single letters. When a tool returns nothing, say what "
    "you checked instead of guessing more words. Answer from what you have after a few calls. "
    "Answer in the language of the question, in plain text without tables. Use only numbers from "
    "the briefing and tool results. Put task refs in square brackets, for example [T3]. People appear only as "
    "codes, for example [E5]: write the code once where you name the person, never repeat it after each sentence "
    "and never write a person's name. Say plainly what got worse, do not soften it. Earlier answers in this "
    "conversation can be wrong; check them against the data instead of repeating them. You keep no memory between "
    "conversations, so never promise to do something differently next time. When the data does not hold the "
    "answer, say so plainly. Today is %(today)s, the factory time zone is %(timezone)s.")

MACHINE_ARG = {'type': 'string', 'description': 'Machine name, for example M8, or several separated by commas, '
                                               'for example M4, M6. Leave empty for all machines.'}
DATE_ARG = {'type': 'string', 'description': 'Local date, YYYY-MM-DD.'}


def tool(name, description, properties, required=None):
    return {'name': name, 'description': description,
            'schema': {'type': 'object', 'properties': properties, 'required': required or []}}


class MesInsightChatRequest(models.Model):
    _name = 'mes.insight.chat.request'
    _description = 'Question To The MES Assistant'
    _order = 'id desc'

    channel_id = fields.Many2one('discuss.channel', string='Conversation', required=True, ondelete='cascade',
                                 index=True)
    message_id = fields.Many2one('mail.message', string='Question Message', ondelete='set null')
    user_id = fields.Many2one('res.users', string='Asked By', required=True, ondelete='cascade', index=True)
    question = fields.Text(string='Question', required=True)
    private = fields.Boolean(string='Direct Chat', help="Asked in a direct chat with the assistant. Operator "
                                                         "findings are answered only there.")
    answer = fields.Text(string='Answer', help="The answer as the AI wrote it, with people as codes.")
    state = fields.Selection([('pending', 'Waiting'), ('running', 'Being Answered'), ('done', 'Answered'),
                              ('error', 'Failed')],
                             string='Status', default='pending', required=True, index=True)
    llm_run_id = fields.Many2one('mes.llm.run', string='AI Call', ondelete='set null')

    @api.model
    def _claim(self):
        self.env.cr.execute("""
            UPDATE mes_insight_chat_request SET state = 'running', write_date = (now() at time zone 'UTC')
             WHERE id = (SELECT id FROM mes_insight_chat_request WHERE state = 'pending'
                          ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING id""")
        row = self.env.cr.fetchone()
        self.env.cr.commit()
        return self.browse(row[0]) if row else self.browse()

    @api.model
    def _expire(self):
        stale = self.search([('state', '=', 'running'),
                             ('write_date', '<', fields.Datetime.now() - timedelta(minutes=STALE_MINUTES))])
        stale.write({'state': 'error'})
        assistant = self.env['mes.insight.assistant']
        for request in stale:
            assistant._reply(request.channel_id, '', assistant.with_context(lang=request.user_id.lang)._stopped_text(),
                             request.user_id)

    @api.model
    def _cron_answer(self):
        self._expire()
        self.env.cr.commit()
        engine = self.env['mes.insight.engine']._with_deadline()
        for _attempt in range(20):
            if engine._out_of_time():
                cron = self.env.ref('mes_insight.ir_cron_mes_insight_chat', raise_if_not_found=False)
                if cron and self.search_count([('state', '=', 'pending')]):
                    cron.sudo()._trigger()
                    self.env.cr.commit()
                return
            request = self._claim()
            if not request:
                return
            request.invalidate_recordset()
            try:
                request._process()
                self.env.cr.commit()
            except Exception:
                _logger.exception("MES Assistant could not answer request %s", request.id)
                self.env.cr.rollback()
                request.write({'state': 'error'})
                self.env.cr.commit()

    def _process(self):
        self.ensure_one()
        assistant = self.env['mes.insight.assistant']
        user = self.user_id
        member = self.channel_id.channel_member_ids.filtered(lambda item: item.partner_id == assistant._partner())
        if member:
            member._notify_typing(True)
            self.env.cr.commit()
        history = []
        earlier = self.search([('channel_id', '=', self.channel_id.id), ('user_id', '=', user.id),
                               ('state', '=', 'done'), ('id', '<', self.id)], order='id desc', limit=HISTORY_TURNS)
        for previous in reversed(earlier):
            answer = previous.answer or ''
            if len(answer) > HISTORY_ANSWER_CHARS:
                answer = answer[:HISTORY_ANSWER_CHARS] + ' ...'
            history += [{'role': 'user', 'content': previous.question[:HISTORY_QUESTION_CHARS]},
                        {'role': 'assistant', 'content': answer}]
        text, run, note = assistant._answer(user, self.question, history, record=self, private=self.private)
        self.write({'answer': text, 'state': 'done' if run and run.state != 'error' else 'error',
                    'llm_run_id': run.id if run else False})
        assistant._reply(self.channel_id, text, note, user)
        if member:
            member._notify_typing(False)


class DiscussChannel(models.Model):
    _inherit = 'discuss.channel'

    def _message_post_after_hook(self, message, msg_vals):
        result = super()._message_post_after_hook(message, msg_vals)
        self.env['mes.insight.assistant']._on_message(self, message)
        return result


class MesInsightAssistant(models.AbstractModel):
    _name = 'mes.insight.assistant'
    _description = 'MES Assistant In Discuss'

    @api.model
    def _partner(self):
        user = self.env.ref('mes_insight.user_mes_assistant', raise_if_not_found=False)
        return user.sudo().partner_id if user else self.env['res.partner']

    @api.model
    def _allowed(self, user):
        return user.has_group('mes_insight.group_mes_ai_assistant')

    @api.model
    def _sees_operators(self, user, private=True):
        return private and user.has_group('mes_core.group_mes_manager')

    @api.model
    def _on_message(self, channel, message):
        partner = self._partner()
        if not partner or message.message_type != 'comment' or message.author_id == partner:
            return
        direct = channel.channel_type == 'chat' and partner in channel.channel_member_ids.partner_id
        mentioned = partner in message.partner_ids
        if not (direct or mentioned):
            return
        user = message.author_id.user_ids[:1]
        question = html2plaintext(message.body or '').replace('@%s' % partner.name, '').strip()
        if not user or not question:
            return
        if not self._allowed(user):
            return
        Request = self.env['mes.insight.chat.request'].sudo()
        if Request.search_count([('message_id', '=', message.id)]):
            return
        Request.create({
            'channel_id': channel.id, 'message_id': message.id, 'user_id': user.id, 'question': question,
            'private': direct})
        cron = self.env.ref('mes_insight.ir_cron_mes_insight_chat', raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    @api.model
    def _no_access_text(self):
        return _("You do not have access to MES insights. Ask an MES manager to give you the technician or "
                 "manager role.")

    @api.model
    def _reply(self, channel, text, note, user):
        partner = self._partner()
        digest = self.env['mes.shift.digest']
        paragraphs = [digest._linked(part) for part in (text or '').split('\n') if part.strip()]
        if not paragraphs:
            paragraphs = [escape(note or self.with_context(lang=user.lang)._failed_text())]
            note = ''
        body = Markup('').join(Markup('<p>%s</p>') % paragraph for paragraph in paragraphs)
        if note:
            body += Markup('<p><small><i>%s</i></small></p>') % note
        channel.sudo().with_context(mail_create_nosubscribe=True).message_post(
            body=body, author_id=partner.id, message_type='comment', subtype_xmlid='mail.mt_comment')

    @api.model
    def _failed_text(self):
        return _("The AI did not answer. Try again in a minute or ask an MES administrator to check the AI "
                 "settings.")

    @api.model
    def _tools(self, user, private=True):
        tools = [
            tool('overview', "What got worse or better, ongoing and recurring problems with the fixes tried "
                             "before, and open tasks, for the last hours.",
                 {'hours': {'type': 'integer', 'description': 'Hours back from now, 1 to 720.'}, 'machine': MACHINE_ARG},
                 ['hours']),
            tool('shift_details', "One day of one or more machines shift by shift: run hours, the biggest stop "
                                  "reasons with minutes and operator comments, the biggest waste counts, and the "
                                  "tasks and help requests of those shifts with what was written in them.",
                 {'machine': MACHINE_ARG, 'date': DATE_ARG,
                  'shift': {'type': 'string', 'description': 'Part of the shift name, for example Morning. Leave '
                                                             'empty for every shift of the day.'},
                  'wheel': {'type': 'integer', 'description': 'Only stop reasons and waste counts of this wheel.'},
                  'text': {'type': 'string', 'description': 'Only stop reasons and waste counts whose name '
                                                            'contains one of these words.'}},
                 ['machine', 'date']),
            tool('tasks', "MaintainX tasks and help requests of a period: title, state, asset machine and the "
                          "machines named in the text (with a mismatch note), description, comments, operator "
                          "confirmation, technician work and the fixes read from it. A task counts for a machine "
                          "when it is the asset or its title or description names it.",
                 {'machine': MACHINE_ARG,
                  'text': {'type': 'string', 'description': 'Words to look for in the title, description and '
                                                            'comments; the best matches come first.'},
                  'date_from': DATE_ARG, 'date_to': DATE_ARG,
                  'open_only': {'type': 'boolean', 'description': 'Also open tasks created earlier, and only open '
                                                                  'ones.'},
                  'limit': {'type': 'integer', 'description': 'Default 10, at most 20.'}}),
            tool('problem_history', "Every occurrence of problems whose name contains the text, with the fixes "
                                    "tried each time and whether they held.",
                 {'text': {'type': 'string', 'description': 'Part of the stop reason or waste count name.'},
                  'machine': MACHINE_ARG}, ['text']),
            tool('search_fixes', "Fixes the MES already read from tasks, comments and installed parts, whose "
                                 "text or target contains the words. For the full text of tasks use tasks.",
                 {'text': {'type': 'string'}, 'machine': MACHINE_ARG,
                  'days': {'type': 'integer', 'description': 'Days back, default 180.'}}, ['text']),
            tool('machine_kpis', "Run hours, good pieces, ideal pieces, availability, performance and OEE per "
                                 "machine between two dates.",
                 {'date_from': DATE_ARG, 'date_to': DATE_ARG, 'machine': MACHINE_ARG}, ['date_from', 'date_to']),
            tool('changes', "Every stop reason, waste count and the unaccounted loss whose rate per run hour in the "
                            "last hours differs from the days before by at least 20 percent and by more than the "
                            "MES limits, worse and better, "
                            "with both rates, the change in percent and the extra minutes, stops or pieces.",
                 {'hours': {'type': 'integer', 'description': 'Recent period in hours, default 24.'},
                  'compare_days': {'type': 'integer', 'description': 'Days before the recent period to compare '
                                                                     'with, default 7.'},
                  'machine': MACHINE_ARG,
                  'limit': {'type': 'integer', 'description': 'How many worse and better per machine, default 8.'}}),
            tool('trend', "Rate per run hour of the stop reasons or waste counts whose name contains the text, per "
                          "day or per shift, with the direction of the last period, the halves of the period, the "
                          "lowest point and the slope per day.",
                 {'machine': {'type': 'string', 'description': 'Machine name, for example M9.'},
                  'text': {'type': 'string', 'description': 'Part of the stop reason or waste count name, for '
                                                            'example small flap.'},
                  'days': {'type': 'integer', 'description': 'Days back, default 14, at most 60.'},
                  'bucket': {'type': 'string', 'enum': ['day', 'shift'], 'description': 'Default day.'}},
                 ['machine', 'text']),
            tool('top_losses', "The biggest stop reasons by minutes and waste counts by pieces between two dates.",
                 {'date_from': DATE_ARG, 'date_to': DATE_ARG, 'machine': MACHINE_ARG,
                  'limit': {'type': 'integer', 'description': 'How many of each, default 10.'}},
                 ['date_from', 'date_to']),
        ]
        if self._sees_operators(user, private):
            tools += [
                tool('operator_findings', "Operators compared with a typical operator on the same machine: every "
                                          "metric with its finding (gap, strength, unique or neutral), and the "
                                          "coverage that tells how much each operator worked and why someone "
                                          "was not compared.",
                     {'employee': {'type': 'string', 'description': 'Employee codes like E5 or E5,E7, or empty for '
                                                                    'all.'},
                      'machine': MACHINE_ARG}),
                tool('find_employee', "Codes of employees whose name contains the text.",
                     {'name': {'type': 'string'}}, ['name']),
            ]
        return tools

    @api.model
    def _machines(self, user, name):
        domain = [('company_id', 'in', user.company_ids.ids + [False]), ('machine_settings_id', '!=', False)]
        Workcenter = self.env['mrp.workcenter'].sudo()
        if not name:
            return Workcenter.search(domain)
        found = Workcenter
        for part in re.split(r'[,;]+', str(name)):
            part = part.strip()
            if not part:
                continue
            match = Workcenter.search(domain + [('name', '=ilike', part)])
            if not match and part.isdigit():
                match = Workcenter.search(domain + [('name', '=ilike', 'M%s' % part)])
            found |= match
        return found

    @api.model
    def _local_range(self, user, date_from, date_to):
        tz = pytz.timezone(user.company_id.tz or 'UTC')
        start = tz.localize(datetime.combine(fields.Date.to_date(date_from), datetime.min.time()))
        end = tz.localize(datetime.combine(fields.Date.to_date(date_to) + timedelta(days=1), datetime.min.time()))
        return (start.astimezone(pytz.utc).replace(tzinfo=None), end.astimezone(pytz.utc).replace(tzinfo=None),
                fields.Date.to_date(date_from), fields.Date.to_date(date_to))

    @api.model
    def _execute(self, user, name, arguments, private=True):
        if name not in {item['name'] for item in self._tools(user, private)}:
            return {'error': 'This tool is not available to this user.'}
        arguments = {key: value for key, value in (arguments or {}).items() if key != 'private'}
        try:
            if name in ('overview', 'changes'):
                return getattr(self, '_tool_%s' % name)(user, private=private, **arguments)
            return getattr(self, '_tool_%s' % name)(user, **arguments)
        except (TypeError, ValueError) as error:
            return {'error': 'Wrong arguments: %s' % error}

    @api.model
    def _tool_overview(self, user, hours=24, machine=None, private=True):
        hours = max(1, min(int(hours or 24), 720))
        machines = self._machines(user, machine) if machine else None
        if machine and not machines:
            return {'error': 'No machine named %s' % machine}
        engine = self.env['mes.insight.engine'].sudo()
        return engine._insight_context(user.company_id, fields.Datetime.now(), hours, machines,
                                       with_operators=self._sees_operators(user, private))

    @api.model
    def _tool_problem_history(self, user, text, machine=None):
        machines = self._machines(user, machine)
        incidents = self.env['mes.incident'].sudo().search(
            [('machine_id', 'in', machines.ids), ('name', 'ilike', text)], limit=10)
        engine = self.env['mes.insight.engine'].sudo()
        return {'problems': [{
            'problem': incident.name,
            'times_occurred': incident.episode_count,
            'state': incident.state,
            'occurrences': [engine._episode_entry(episode, with_history=False)
                            for episode in incident.episode_ids.sorted('date_start')[-8:]],
            'fix_record': [{'type': stat.action_type, 'target': stat.target_label, 'times': stat.attempts,
                            'durable': stat.durable, 'temporary': stat.temporary, 'no_effect': stat.no_effect,
                            'median_run_days_held': stat.median_days}
                           for stat in self.env['mes.fix.stat'].sudo().search([('incident_id', '=', incident.id)])],
        } for incident in incidents]}

    @api.model
    def _tool_search_fixes(self, user, text, machine=None, days=180):
        machines = self._machines(user, machine)
        since = fields.Datetime.now() - timedelta(days=max(1, min(int(days or 180), 730)))
        actions = self.env['mes.action'].sudo().search([
            ('machine_id', 'in', machines.ids), ('moment', '>=', since), ('review_state', '!=', 'wrong'),
            '|', '|', ('name', 'ilike', text), ('evidence', 'ilike', text), ('target_label', 'ilike', text)],
            limit=MAX_LIST)
        return {'fixes': [{
            'ref': 'A%s' % action.id, 'machine': action.machine_id.name,
            'when': fields.Datetime.to_string(action.moment), 'type': action.action_type, 'what': action.name,
            'target': action.target_label, 'by': '[E%s]' % action.employee_id.id if action.employee_id else None,
            'source': action.source, 'linked_problem': action.primary_link_id.incident_id.name or None,
            'effect': action.effect or None, 'durability': action.durability or None,
        } for action in actions]}

    @api.model
    def _tool_machine_kpis(self, user, date_from, date_to, machine=None):
        machines = self._machines(user, machine)
        _start, _end, first, last = self._local_range(user, date_from, date_to)
        rows = self.env['mes.product.oee'].sudo().read_group(
            [('workcenter_id', 'in', machines.ids), ('row_kind', '=', 'machine'),
             ('shift_date', '>=', first), ('shift_date', '<=', last)],
            ['planned_sec:sum', 'run_sec:sum', 'good_qty:sum', 'ideal_qty:sum', 'stop_count:sum'],
            ['workcenter_id'], lazy=False)
        result = []
        for row in rows:
            planned, run, good, ideal = row['planned_sec'], row['run_sec'], row['good_qty'], row['ideal_qty']
            availability = run / planned if planned else 0.0
            performance = min(good / ideal, 1.0) if ideal else 0.0
            result.append({
                'machine': row['workcenter_id'][1], 'planned_hours': round(planned / 3600.0, 1),
                'run_hours': round(run / 3600.0, 1), 'good_pieces': round(good), 'ideal_pieces': round(ideal),
                'availability_pct': round(availability * 100.0, 1), 'performance_pct': round(performance * 100.0, 1),
                'oee_pct': round(availability * performance * 100.0, 1), 'stops': row['stop_count'],
            })
        return {'date_from': date_from, 'date_to': date_to, 'machines': result}

    @api.model
    def _tool_changes(self, user, hours=24, compare_days=7, machine=None, limit=8, private=False):
        machines = self._machines(user, machine)
        if machine and not machines:
            return {'error': 'No machine named %s' % machine}
        engine = self.env['mes.insight.engine'].sudo()
        hours = max(1, min(int(hours or 24), 168))
        compare_days = max(1, min(int(compare_days or 7), 30))
        limit = max(1, min(int(limit or 8), 20))
        return {'hours': hours, 'compare_days': compare_days,
                'note': 'the running shift is included; rates are per run hour; severity is the change in '
                        'multiples of the MES anomaly limit; routine reasons are left out unless frequent',
                'machines': [engine._changes(item, hours, compare_days, limit,
                                             operators=self._sees_operators(user, private)) for item in machines]}

    @api.model
    def _tool_trend(self, user, machine, text, days=14, bucket='day'):
        machines = self._machines(user, machine)
        if len(machines) != 1:
            return {'error': 'Name one machine, for example M9.'}
        engine = self.env['mes.insight.engine'].sudo()
        return engine._trend(machines, text, max(2, min(int(days or 14), 60)),
                             'shift' if bucket == 'shift' else 'day')

    @api.model
    def _tool_top_losses(self, user, date_from, date_to, machine=None, limit=10):
        machines = self._machines(user, machine)
        _start, _end, first, last = self._local_range(user, date_from, date_to)
        limit = max(1, min(int(limit or 10), 30))
        docs = [('performance_id.machine_id', 'in', machines.ids), ('performance_id.date', '>=', first),
                ('performance_id.date', '<=', last)]
        stops = self.env['mes.performance.alarm'].sudo().read_group(
            docs, ['duration:sum'], ['loss_id'], orderby='duration desc', limit=limit, lazy=False)
        production = machines.mapped('production_count_id').ids
        waste = self.env['mes.performance.rejection'].sudo().read_group(
            docs + [('reason_id', 'not in', production)], ['qty:sum'], ['reason_id'], orderby='qty desc',
            limit=limit, lazy=False)
        return {
            'date_from': date_from, 'date_to': date_to,
            'stops': [{'reason': row['loss_id'][1], 'stops': row['__count'], 'minutes': round(row['duration'] or 0.0)}
                      for row in stops if row['loss_id']],
            'waste': [{'count': row['reason_id'][1], 'pieces': round(row['qty'] or 0.0)}
                      for row in waste if row['reason_id']],
        }

    @api.model
    def _tool_operator_findings(self, user, employee=None, machine=None):
        engine = self.env['mes.insight.engine'].sudo()
        company = user.company_id
        engine._refresh_operators(company)
        employees = None
        codes = [code.strip().upper() for code in (employee or '').replace(';', ',').split(',') if code.strip()]
        ids = [int(code[1:]) for code in codes if code.startswith('E') and code[1:].isdigit()]
        if ids:
            employees = self.env['hr.employee'].sudo().browse(ids).exists()
        machines = self._machines(user, machine) if machine else None
        return {
            'note': "metrics with finding neutral are within the usual range of the operators of that machine",
            'metrics': engine._operator_context(company, employees=employees, machines=machines,
                                                include_neutral=True),
            'coverage': engine._operator_coverage(company, employees=employees),
        }

    @api.model
    def _tool_find_employee(self, user, name):
        employees = self.env['hr.employee'].sudo().search(
            [('name', 'ilike', name), ('company_id', 'in', user.company_ids.ids + [False])], limit=10)
        return {'employees': [{'code': 'E%s' % employee.id} for employee in employees]}

    @api.model
    def _answer(self, user, question, history=None, record=None, private=True):
        company = user.company_id
        if not self.env['mes.llm.run']._configured(company):
            return '', None, self.with_context(lang=user.lang)._failed_text()
        tz = pytz.timezone(company.tz or 'UTC')
        today = pytz.utc.localize(fields.Datetime.now()).astimezone(tz).date()
        system = CHAT_SYSTEM % {'today': fields.Date.to_string(today), 'timezone': tz.zone}
        named = self._named_machines(user, question)[:CONTEXT_MACHINES]
        briefing = self._briefing(user, named or None, operators=self._sees_operators(user, private))
        parts = ['MES briefing:\n%s' % json.dumps(briefing, ensure_ascii=False, default=str)]
        if named:
            briefing['question_context'] = self._question_context(user, named)
            parts.append('Tasks and open problems of the machines named in the question:\n%s' % json.dumps(
                briefing['question_context'], ensure_ascii=False, default=str))
        parts.append('Question:\n%s' % question)
        prompt = '\n\n'.join(parts)
        messages = list(history or []) + [{'role': 'user', 'content': prompt}]
        text, run = self.env['mes.llm.run']._chat(
            system, messages, self._tools(user, private),
            lambda name, arguments: self._execute(user, name, arguments, private),
            company=company, record=record, prompt_version=CHAT_PROMPT_VERSION)
        if run.state == 'error':
            note = self.with_context(lang=user.lang)._failed_text()
            if user.has_group('mes_core.group_mes_administrator') and run.error:
                note = '%s (%s)' % (note, run.error[:300])
            return '', run, note
        output = json.loads(run.output_json or '{}')
        trace = output.get('tools', [])
        allowed = collect_numbers([item.get('result') for item in trace] + [briefing, question, system])
        missing = unknown_numbers(text, allowed)
        notes = []
        if output.get('truncated'):
            notes.append(self.with_context(lang=user.lang)._cut_text())
        if missing:
            run._reject('Numbers not found in the tool results: %s' % ', '.join(missing))
            notes.append(self.with_context(lang=user.lang)._unverified_text(missing))
        return text, run, ' '.join(notes)

    @api.model
    def _compact_change(self, row):
        return {key: value for key, value in row.items() if value not in (None, [], '') and key != 'kind'}

    @api.model
    def _briefing(self, user, machines=None, operators=False):
        engine = self.env['mes.insight.engine'].sudo()
        machines = machines or self._machines(user, None)
        result = {'changes_last_24h_vs_previous_7_days': [], 'open_problems': []}
        for machine in machines.sorted(lambda item: ({'high': 0, 'normal': 1, 'idle': 2}.get(
                item.insight_priority, 1), item.name)):
            changes = engine._changes(machine, 24, 7, BRIEFING_WORSE, operators=operators)
            if changes['worse'] or changes['better'] or changes.get('long_running'):
                result['changes_last_24h_vs_previous_7_days'].append({
                    'machine': machine.name, 'priority': machine.insight_priority,
                    'run_hours_last_24h': changes['recent_run_hours'],
                    'totals': changes.get('totals'),
                    'worse': [self._compact_change(row) for row in changes['worse']],
                    'better': [self._compact_change(row) for row in changes['better'][:BRIEFING_BETTER]],
                    'long_running': changes.get('long_running') or [],
                })
        episodes = self.env['mes.incident.episode'].sudo().search(
            [('machine_id', 'in', machines.ids), ('state', '=', 'open'),
             '|', ('peak_level', 'in', ('critical', 'new')), ('bad_shifts', '>=', 2)],
            order='date_start desc', limit=BRIEFING_EPISODES).sorted('date_start')
        result['open_problems'] = [{
            'problem': episode.incident_id.name, 'came_back': episode.sequence_no > 1,
            'since': self._local_text(user, episode.date_start), 'bad_shifts': episode.bad_shifts,
        } for episode in episodes]
        return result

    @api.model
    def _stopped_text(self):
        return _("The answer to your last question was stopped by the server time limit. Ask again, or ask an "
                 "administrator to raise limit_time_real_cron.")

    @api.model
    def _cut_text(self):
        return _("The answer was cut off by the length limit. Ask for the rest or a narrower question.")

    @api.model
    def _unverified_text(self, missing):
        return _("These numbers were not found in the data and may be wrong: %s", ', '.join(missing))

    @api.model
    def action_open_chat(self):
        partner = self._partner()
        channel = self.env['discuss.channel'].channel_get([partner.id])
        return {
            'type': 'ir.actions.client',
            'tag': 'mail.action_discuss',
            'context': {'active_id': channel.id},
        }
