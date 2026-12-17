import re
from datetime import timedelta

import pytz

from odoo import models, fields, api
from odoo.tools import html2plaintext

from ..tools.insight_math import WHEEL_PATTERN, mentioned_machines, mentions_wheel

TASK_LIMIT = 10
TASK_CANDIDATES = 400
DESCRIPTION_CHARS = 1200
COMMENT_CHARS = 500
COMMENTS_PER_TASK = 10
SHIFT_TASK_TEXT = 400
SHIFT_ROWS = 8
CONTEXT_DAYS = 3
CONTEXT_TASKS = 6
DONE_STATES = ('done', 'cancel', 'help_completed', 'help_rejected')


def words(text):
    return [word for word in re.split(r'[\s,;/]+', (text or '').lower()) if len(word) >= 2]


class MesInsightAssistant(models.AbstractModel):
    _inherit = 'mes.insight.assistant'

    @api.model
    def _local_text(self, user, moment, with_time=True):
        if not moment:
            return None
        tz = pytz.timezone(user.company_id.tz or 'UTC')
        local = pytz.utc.localize(moment).astimezone(tz)
        return local.strftime('%Y-%m-%d %H:%M' if with_time else '%Y-%m-%d')

    @api.model
    def _local_today(self, user):
        tz = pytz.timezone(user.company_id.tz or 'UTC')
        return fields.Date.to_string(pytz.utc.localize(fields.Datetime.now()).astimezone(tz).date())

    @api.model
    def _code(self, employee):
        return '[E%s]' % employee.id if employee else None

    @api.model
    def _machine_names(self, user):
        return {machine.name.upper(): machine for machine in self._machines(user, None)}

    @api.model
    def _task_mentions(self, user, task, names=None):
        names = names if names is not None else self._machine_names(user)
        text = ' '.join([task.name or '', html2plaintext(task.description or ''), task.operator_description or ''])
        return [names['M%s' % number] for number in mentioned_machines(text) if 'M%s' % number in names]

    @api.model
    def _task_comments(self, user, task):
        comments = []
        for contribution in task.reason_contribution_ids:
            comments.append((contribution.create_date, {
                'when': self._local_text(user, contribution.create_date), 'by': self._code(contribution.employee_id),
                'kind': contribution.role, 'text': (contribution.format_line() or '')[:COMMENT_CHARS]}))
        history = task.status_history_ids | task.child_ids.mapped('status_history_ids')
        for entry in history:
            if entry.comment:
                comments.append((entry.change_date, {
                    'when': self._local_text(user, entry.change_date), 'by': self._code(entry.employee_id),
                    'kind': 'comment', 'status': entry.status or None, 'text': entry.comment[:COMMENT_CHARS]}))
        if task.operator_confirmation_comment:
            moment = task.operator_confirmed_at or task.write_date
            comments.append((moment, {'when': self._local_text(user, moment), 'by': None,
                                      'kind': 'operator_confirmation',
                                      'text': task.operator_confirmation_comment[:COMMENT_CHARS]}))
        comments.sort(key=lambda item: item[0] or fields.Datetime.now())
        return [item for _moment, item in comments[-COMMENTS_PER_TASK:]]

    @api.model
    def _task_entry(self, user, task, names, full=True):
        states = dict(task._fields['state']._description_selection(self.env))
        mentions = self._task_mentions(user, task, names)
        other = [machine.name for machine in mentions if machine != task.machine_id]
        description = html2plaintext(task.description or '').strip()
        entry = {
            'ref': 'T%s' % task.id,
            'title': task.name,
            'type': 'help_request' if task.task_type == 'kiosk_help' else 'maintainx',
            'state': states.get(task.state, task.state),
            'created': self._local_text(user, task.maintainx_created_at or task.create_date),
            'closed': self._local_text(user, task.closed_at),
            'asset_machine': task.machine_id.name or None,
            'machines_in_text': [machine.name for machine in mentions],
            'machine_mismatch': ('the text names %s but the asset is %s' % (', '.join(other), task.machine_id.name or '-'))
            if other else None,
            'reason': task.reason_snapshot or None,
            'part': task.part_id.display_name or None,
            'pieces': task.piece_ids.mapped('display_name') or None,
            'assignee': self._code(task.assigned_id),
        }
        limit = DESCRIPTION_CHARS if full else SHIFT_TASK_TEXT
        entry['description'] = description[:limit] + (' ...' if len(description) > limit else '') if description else None
        if task.operator_description:
            entry['operator_description'] = task.operator_description[:COMMENT_CHARS]
        comments = self._task_comments(user, task)
        entry['comments'] = comments if full else comments[-3:]
        if full:
            intervals = self.env['mes.task.work.interval'].sudo().search(
                [('task_id', 'in', (task | task.child_ids).ids)], order='start_time', limit=5)
            entry['technician_work'] = [{'from': self._local_text(user, interval.start_time),
                                         'to': self._local_text(user, interval.end_time),
                                         'by': self._code(interval.employee_id)} for interval in intervals]
        entry['data_around_the_work'] = self._task_data(task, mentions)
        actions = self.env['mes.action'].sudo().search(
            [('source_key', '=', 'task:%s' % task.id), ('review_state', '!=', 'wrong')], limit=5)
        entry['fixes_read_from_it'] = [{'ref': 'A%s' % action.id, 'what': action.name,
                                        'target': action.target_label, 'effect': action.effect or None,
                                        'durability': action.durability or None} for action in actions]
        return {key: value for key, value in entry.items() if value not in (None, [], '')}

    @api.model
    def _task_moment(self, task):
        moments = [task.closed_at] + (task.status_history_ids | task.child_ids.mapped('status_history_ids')).mapped(
            'change_date')
        moments += self.env['mes.task.work.interval'].sudo().search(
            [('task_id', 'in', (task | task.child_ids).ids)]).mapped('end_time')
        moments = [moment for moment in moments if moment]
        return max(moments) if moments else task.create_date

    @api.model
    def _task_data(self, task, mentions):
        machines = (task.machine_id | self.env['mrp.workcenter'].concat(*mentions))[:2] if mentions else task.machine_id
        if not machines:
            return None
        text = self._task_text(task)
        wheels = sorted({int(number) for number in WHEEL_PATTERN.findall(text)})[:3]
        moment = self._task_moment(task)
        engine = self.env['mes.insight.engine'].sudo()
        return {machine.name: engine._around(machine, moment, wheels) for machine in machines}

    @api.model
    def _task_text(self, task):
        history = task.status_history_ids | task.child_ids.mapped('status_history_ids')
        return ' '.join([task.name or '', html2plaintext(task.description or ''), task.operator_description or '',
                         task.reason_snapshot or '', task.operator_confirmation_comment or '']
                        + [line.format_line() or '' for line in task.reason_contribution_ids]
                        + [entry.comment or '' for entry in history]).lower()

    @api.model
    def _tasks_between(self, user, start, end, machines=None, with_open=False):
        names = self._machine_names(user)
        worked = self.env['mes.task.work.interval'].sudo().search(
            [('start_time', '<', end), '|', ('end_time', '=', False), ('end_time', '>=', start)]).mapped('task_id')
        worked |= worked.mapped('parent_id')
        activity = ['|', '|', '|', ('create_date', '>=', start), ('closed_at', '>=', start),
                    ('status_history_ids.change_date', '>=', start), ('id', 'in', worked.ids)]
        if with_open:
            activity = ['|', ('state', 'not in', DONE_STATES)] + activity
        domain = [('company_id', 'in', user.company_ids.ids), ('parent_id', '=', False),
                  ('create_date', '<', end)] + activity
        tasks = self.env['mes.task'].sudo().search(domain, order='create_date desc', limit=TASK_CANDIDATES)
        if machines:
            wanted = set(machines.ids)
            tasks = tasks.filtered(lambda task: task.machine_id.id in wanted or any(
                machine.id in wanted for machine in self._task_mentions(user, task, names)))
        return tasks, names

    @api.model
    def _named_machines(self, user, text):
        names = self._machine_names(user)
        found = self.env['mrp.workcenter']
        for number in mentioned_machines(text):
            found |= names.get('M%s' % number, self.env['mrp.workcenter'])
        lowered = (text or '').lower()
        for name, machine in names.items():
            if not re.fullmatch(r'M\d+', name) and re.search(r'(?<!\w)%s(?!\w)' % re.escape(name.lower()), lowered):
                found |= machine
        return found

    @api.model
    def _question_context(self, user, machines):
        now = fields.Datetime.now()
        tasks, names = self._tasks_between(user, now - timedelta(days=CONTEXT_DAYS), now, machines)
        episodes = self.env['mes.incident.episode'].sudo().search(
            [('machine_id', 'in', machines.ids), ('state', '=', 'open')], order='date_start desc', limit=15)
        return {
            'machines': machines.mapped('name'),
            'tasks_last_%s_days' % CONTEXT_DAYS: [self._task_entry(user, task, names, full=False)
                                                  for task in tasks[:CONTEXT_TASKS]],
            'tasks_found': len(tasks),
            'open_problems': [{'ref': 'EP%s' % episode.id, 'problem': episode.incident_id.name,
                               'started': self._local_text(user, episode.date_start),
                               'bad_shifts': episode.bad_shifts, 'worst_level': episode.peak_level}
                              for episode in episodes],
        }

    @api.model
    def _tool_tasks(self, user, machine=None, text=None, date_from=None, date_to=None, open_only=False,
                    limit=TASK_LIMIT):
        machines = self._machines(user, machine) if machine else None
        if machine and not machines:
            return {'error': 'No machine named %s' % machine}
        date_to = date_to or self._local_today(user)
        date_from = date_from or fields.Date.to_string(fields.Date.to_date(date_to) - timedelta(days=7))
        start, end, _first, _last = self._local_range(user, date_from, date_to)
        tasks, names = self._tasks_between(user, start, end, machines, with_open=bool(open_only))
        if open_only:
            tasks = tasks.filtered(lambda task: task.state not in DONE_STATES)
        limit = max(1, min(int(limit or TASK_LIMIT), 20))
        result = {'date_from': date_from, 'date_to': date_to,
                  'machines': machines.mapped('name') if machines else 'all',
                  'note': 'tasks whose asset is the machine or whose title or description names it'}
        needles = words(text)
        if needles:
            scored = []
            for task in tasks:
                body = self._task_text(task)
                score = sum(1 for needle in needles if needle in body)
                if score:
                    scored.append((score, task))
            if scored:
                scored.sort(key=lambda item: (-item[0], -item[1].id))
                tasks = self.env['mes.task'].concat(*[task for _score, task in scored])
            else:
                result['text_matched'] = 'no task text contains %s; these are all tasks of the period' % text
        result['tasks_found'] = len(tasks)
        result['tasks'] = [self._task_entry(user, task, names) for task in tasks[:limit]]
        return result

    @api.model
    def _subject_matches(self, name, wheel, needles):
        if wheel and not mentions_wheel(name, wheel):
            return False
        lowered = (name or '').lower()
        return not needles or any(needle in lowered for needle in needles)

    @api.model
    def _tool_shift_details(self, user, machine, date, shift=None, wheel=None, text=None):
        machines = self._machines(user, machine)
        if not machines:
            return {'error': 'No machine named %s' % machine}
        day = fields.Date.to_date(date)
        engine = self.env['mes.insight.engine'].sudo()
        anomaly = self.env['mes.anomaly.report'].sudo()
        now = fields.Datetime.now()
        wheel = int(wheel) if wheel else 0
        needles = words(text)
        result = {'date': date, 'filter': {'wheel': wheel or None, 'text': text or None}, 'machines': []}
        for item in machines:
            docs = self.env['mes.machine.performance'].sudo().search(
                [('machine_id', '=', item.id), ('date', '=', day), ('shift_id', '!=', False)])
            shift_names = sorted(set(docs.mapped('shift_id.name')))
            if shift:
                chosen = docs.filtered(lambda doc: shift.lower() in (doc.shift_id.name or '').lower()
                                       or shift.lower() in (doc.shift_id.code or '').lower())
                docs = chosen or docs
            windows = {doc.id: anomaly._doc_window(doc) for doc in docs}
            facts = engine._doc_facts(item, docs, windows, now) if docs else {}
            entry = {'machine': item.name, 'shifts_of_the_day': shift_names, 'shifts': []}
            for doc in docs.sorted(lambda doc: windows[doc.id][0]):
                entry['shifts'].append(self._shift_entry(user, item, doc, windows[doc.id], facts[doc.id],
                                                         wheel, needles, now))
            if docs:
                start = min(window[0] for window in windows.values())
                finish = max(window[1] for window in windows.values())
                tasks, names = self._tasks_between(user, start, finish, item)
                entry['tasks_in_these_shifts'] = [self._task_entry(user, task, names, full=False)
                                                  for task in tasks[:6]]
            result['machines'].append(entry)
        return result

    @api.model
    def _shift_entry(self, user, machine, doc, window, fact, wheel, needles, now):
        engine = self.env['mes.insight.engine'].sudo()
        hours = fact['runtime'] / 3600.0
        stops = []
        for event_id, (count, seconds) in fact['stops'].items():
            name = engine._subject_name('stop', event_id) or ''
            if self._subject_matches(name, wheel, needles):
                stops.append((seconds, event_id, name, count))
        stops.sort(key=lambda row: -row[0])
        comments = {}
        alarms = self.env['mes.performance.alarm'].sudo().search(
            [('performance_id', '=', doc.id), ('comment', '!=', False), ('comment', '!=', '')], order='start_time')
        for alarm in alarms:
            comments.setdefault(alarm.loss_id.id, []).append(
                '%s %s' % (self._local_text(user, alarm.start_time)[11:], alarm.comment[:200]))
        waste = []
        for count_id, qty in fact['waste'].items():
            name = engine._subject_name('waste', count_id) or ''
            if self._subject_matches(name, wheel, needles):
                waste.append((qty, name))
        waste.sort(key=lambda row: -row[0])
        entry = {
            'shift': doc.shift_id.name,
            'report': doc.name,
            'from': self._local_text(user, window[0]),
            'to': self._local_text(user, window[1]),
            'finished': window[1] <= now,
            'run_hours': round(hours, 1),
            'stops': [dict({'reason': name, 'stops': count, 'minutes': round(seconds / 60.0, 1)},
                           **({'comments': comments[event_id][:3]} if event_id in comments else {}))
                      for seconds, event_id, name, count in stops[:SHIFT_ROWS]],
            'waste': [{'count': name, 'pieces': round(qty),
                       'pieces_per_run_hour': round(qty / hours, 1) if hours else None}
                      for qty, name in waste[:SHIFT_ROWS]],
        }
        if len(stops) > SHIFT_ROWS or len(waste) > SHIFT_ROWS:
            entry['more'] = '%s more stop reasons and %s more waste counts' % (
                max(0, len(stops) - SHIFT_ROWS), max(0, len(waste) - SHIFT_ROWS))
        if not wheel and not needles and fact['unaccounted'] is not None:
            entry['unaccounted_pieces'] = round(fact['unaccounted'])
        return entry
