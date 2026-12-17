from datetime import timedelta

from odoo import models, fields, api

from ..tools.insight_math import inside, median, overlap, subtract_intervals

METRICS = [
    ('output', 'Output Vs Ideal (%)'),
    ('stops', 'Stops / Run Hour'),
    ('downtime', 'Downtime Min / Run Hour'),
    ('recovery', 'Minutes To Clear A Stop'),
    ('frequency', 'Stops / Run Hour For A Reason'),
    ('waste', 'Waste / Run Hour'),
    ('unique', 'Fix Only This Person Has Done'),
]
VERDICTS = [
    ('strength', 'Strength'),
    ('neutral', 'Usual'),
    ('gap', 'Needs Support'),
    ('unique', 'Unique Skill'),
]
UNIQUE_DAYS = 90
OPERATOR_MAX_AGE_HOURS = 3


class MesOperatorInsight(models.Model):
    _name = 'mes.operator.insight'
    _description = 'Operator Compared With Colleagues'
    _order = 'verdict_rank desc, abs_excess desc, id'

    employee_id = fields.Many2one('hr.employee', string='Employee', required=True, index=True, ondelete='cascade')
    machine_id = fields.Many2one('mrp.workcenter', string='Machine', index=True, ondelete='cascade')
    company_id = fields.Many2one('res.company', string='Company', index=True)
    metric = fields.Selection(METRICS, string='Metric', required=True)
    subject = fields.Char(string='Reason')
    loss_id = fields.Many2one('mes.event', string='Stop Reason', ondelete='cascade')
    count_id = fields.Many2one('mes.counts', string='Waste Count', ondelete='cascade')
    own_value = fields.Float(string='Employee Value', group_operator=False)
    peer_value = fields.Float(string='Colleagues Value', group_operator=False)
    own_n = fields.Integer(string='Employee Cases', group_operator=False)
    peer_n = fields.Integer(string='Colleague Cases', group_operator=False)
    own_hours = fields.Float(string='Employee Run Hours', group_operator=False)
    peer_hours = fields.Float(string='Colleague Run Hours', group_operator=False)
    excess = fields.Float(string='Difference In Total', group_operator='sum',
                          help="Extra stops, minutes or pieces compared with the colleagues' rate over the "
                               "employee's run time. Negative means better than colleagues.")
    abs_excess = fields.Float(group_operator=False)
    verdict = fields.Selection(VERDICTS, string='Finding', required=True, index=True)
    verdict_rank = fields.Integer(group_operator=False)
    confidence = fields.Selection([('low', 'Little Data'), ('high', 'Enough Data')], string='Data',
                                  required=True)
    two_machine_hours = fields.Float(
        string='Hours On Two Machines', group_operator=False,
        help="Time the employee was logged in on another machine at the same time; it is left out of the "
             "comparison.")
    period_days = fields.Integer(string='Period (days)', group_operator=False)
    computed_at = fields.Datetime(string='Computed')


class MesInsightEngine(models.AbstractModel):
    _inherit = 'mes.insight.engine'

    @api.model
    def _refresh_operators(self, company, max_age_hours=OPERATOR_MAX_AGE_HOURS):
        newest = self.env['mes.operator.insight'].sudo().search(
            [('company_id', '=', company.id)], order='computed_at desc', limit=1)
        if newest and newest.computed_at >= fields.Datetime.now() - timedelta(hours=max_age_hours):
            return False
        self._rebuild_operators(company)
        return True

    @api.model
    def _operator_coverage(self, company, employees=None):
        days = company.mes_insight_operator_days or 30
        now = fields.Datetime.now()
        start = now - timedelta(days=days)
        domain = [('role', '=', 'operator'), ('workcenter_id.company_id', '=', company.id),
                  ('login_at', '<', now), '|', ('logout_at', '=', False), ('logout_at', '>', start)]
        if employees:
            domain.append(('employee_id', 'in', employees.ids))
        logged = {}
        for entry in self.env['mes.performance.login.entry'].sudo().search(domain):
            seconds = (min(entry.logout_at or now, now) - max(entry.login_at, start)).total_seconds()
            key = (entry.employee_id, entry.workcenter_id)
            logged[key] = logged.get(key, 0.0) + max(0.0, seconds)
        rows = {}
        for row in self.env['mes.operator.insight'].sudo().search([('company_id', '=', company.id),
                                                                   ('metric', '=', 'stops')]):
            rows[(row.employee_id, row.machine_id)] = row
        minimum = company.mes_insight_operator_hours or 8.0
        result = []
        for (employee, machine), seconds in sorted(logged.items(), key=lambda item: (item[0][0].id, item[0][1].name)):
            row = rows.get((employee, machine))
            if row:
                reason = 'compared' if row.peer_n >= 2 else 'only_operator_with_enough_time_on_machine'
            else:
                reason = 'run_time_below_minimum'
            result.append({'ref': 'E%s' % employee.id, 'machine': machine.name,
                           'logged_in_hours': round(seconds / 3600.0, 1),
                           'run_hours_alone_on_machine': row.own_hours if row else None,
                           'minimum_run_hours': minimum, 'operators_compared': row.peer_n if row else 0,
                           'status': reason, 'period_days': days})
        seen = {employee for employee, _machine in logged}
        for employee in (employees or self.env['hr.employee']) - self.env['hr.employee'].browse([item.id for item in seen]):
            result.append({'ref': 'E%s' % employee.id, 'machine': None, 'logged_in_hours': 0.0,
                           'run_hours_alone_on_machine': None, 'minimum_run_hours': minimum,
                           'operators_compared': 0, 'status': 'no_operator_login_in_period', 'period_days': days})
        return result

    @api.model
    def _rebuild_operators(self, companies=None):
        companies = companies or self.env['res.company'].sudo().search([])
        Insight = self.env['mes.operator.insight'].sudo()
        Insight.search([('company_id', 'in', companies.ids)]).unlink()
        for company in companies:
            rows = self._operator_rows(company)
            if rows:
                Insight.create(rows)

    @api.model
    def _login_spans(self, company, start, end):
        entries = self.env['mes.performance.login.entry'].sudo().search([
            ('role', '=', 'operator'), ('workcenter_id.company_id', '=', company.id),
            ('login_at', '<', end), '|', ('logout_at', '=', False), ('logout_at', '>', start)])
        spans = {}
        for entry in entries:
            span = (max(entry.login_at, start), min(entry.logout_at or end, end))
            if span[1] > span[0]:
                spans.setdefault((entry.employee_id, entry.workcenter_id), []).append(span)
        return spans

    @api.model
    def _exclusive_spans(self, spans):
        exclusive, doubled = {}, {}
        for (employee, machine), own in spans.items():
            other_machines = [span for (other_employee, other_machine), values in spans.items()
                              if other_employee == employee and other_machine != machine for span in values]
            other_people = [span for (other_employee, other_machine), values in spans.items()
                            if other_machine == machine and other_employee != employee for span in values]
            doubled[(employee, machine)] = sum(overlap(other_machines, start, finish) for start, finish in own)
            exclusive[(employee, machine)] = subtract_intervals(own, other_machines + other_people)
        return exclusive, doubled

    @api.model
    def _machine_activity(self, machine, start, end):
        runs = [(row['start_time'], row['end_time'] or end) for row in self.env['mes.performance.running'].sudo()
                .search_read([('performance_id.machine_id', '=', machine.id), ('start_time', '<', end),
                              '|', ('end_time', '=', False), ('end_time', '>', start)], ['start_time', 'end_time'])]
        excluded = self.env['mes.oee.breakdown'].sudo()._excluded_windows(machine, start, end)
        ignored = set(self.env['mes.event'].sudo().search([('exclude_from_anomalies', '=', True)]).ids)
        stops = []
        for row in self.env['mes.performance.alarm'].sudo().search_read(
                [('performance_id.machine_id', '=', machine.id), ('start_time', '>=', start),
                 ('start_time', '<', end), ('loss_id', '!=', False)], ['loss_id', 'start_time', 'end_time']):
            if row['loss_id'][0] in ignored or inside(excluded, row['start_time']):
                continue
            finish = row['end_time'] or end
            stops.append((row['loss_id'][0], row['start_time'], (finish - row['start_time']).total_seconds()))
        return runs, stops

    @api.model
    def _operator_facts(self, own, runs, stops, waste_rows, output_rows):
        run_sec = sum(overlap(own, run_start, run_end) for run_start, run_end in runs)
        per_loss = {}
        for loss_id, moment, seconds in stops:
            if inside(own, moment):
                count, total = per_loss.get(loss_id, (0, 0.0))
                per_loss[loss_id] = (count + 1, total + seconds)
        waste = {}
        for count_id, row_start, row_end, qty in waste_rows:
            length = (row_end - row_start).total_seconds()
            if length > 0:
                waste[count_id] = waste.get(count_id, 0.0) + qty * overlap(own, row_start, row_end) / length
        good = sum(row[0] for row in output_rows)
        ideal = sum(row[1] for row in output_rows)
        return {'run_sec': run_sec, 'stops': per_loss, 'waste': waste, 'good': good, 'ideal': ideal}

    @api.model
    def _operator_rows(self, company):
        now = fields.Datetime.now()
        days = company.mes_insight_operator_days or 30
        start = now - timedelta(days=days)
        min_hours = company.mes_insight_operator_hours or 8.0
        min_stops = company.mes_insight_operator_stops or 5
        limits = self._limits(company)
        spans = self._login_spans(company, start, now)
        exclusive, doubled = self._exclusive_spans(spans)
        facts = {}
        for machine in {machine for _employee, machine in spans}:
            runs, stops = self._machine_activity(machine, start, now)
            waste_rows = {}
            for row in self.env['mes.performance.login.count'].sudo().search([
                    ('workcenter_id', '=', machine.id), ('date_start', '<', now), ('date_end', '>', start),
                    ('count_id', '!=', machine.production_count_id.id)]):
                waste_rows.setdefault(row.employee_id, []).append((row.count_id.id, row.date_start, row.date_end,
                                                                   row.qty or 0.0))
            output_rows = {}
            if 'mes.product.oee' in self.env:
                for row in self.env['mes.product.oee'].sudo().search([
                        ('workcenter_id', '=', machine.id), ('row_kind', '=', 'machine'),
                        ('date_start', '>=', start), ('operator_id', '!=', False)]):
                    output_rows.setdefault(row.operator_id, []).append((row.good_qty, row.ideal_qty))
            for (employee, span_machine), own in exclusive.items():
                if span_machine == machine:
                    facts[(employee, machine)] = self._operator_facts(
                        own, runs, stops, waste_rows.get(employee, []), output_rows.get(employee, []))
        rows = []
        base = {'company_id': company.id, 'period_days': days, 'computed_at': now}
        for machine in {machine for _employee, machine in facts}:
            crew = {employee: item for (employee, item_machine), item in facts.items()
                    if item_machine == machine and item['run_sec'] / 3600.0 >= min_hours}
            if not crew:
                continue
            for employee, own in crew.items():
                common = dict(base, employee_id=employee.id, machine_id=machine.id,
                              own_hours=round(own['run_sec'] / 3600.0, 1),
                              peer_hours=round(sum(item['run_sec'] for other, item in crew.items()
                                                   if other != employee) / 3600.0, 1),
                              two_machine_hours=round(doubled[(employee, machine)] / 3600.0, 1))
                rows += self._crew_rows(common, employee, crew, min_hours, min_stops, limits)
        rows += self._unique_rows(company, base)
        for row in rows:
            row['abs_excess'] = abs(row.get('excess', 0.0))
            row['verdict_rank'] = {'gap': 3, 'unique': 2, 'strength': 1}.get(row['verdict'], 0)
        return rows

    @api.model
    def _confidence(self, own_hours, min_hours, own_n=None, min_n=None):
        if own_hours < 3 * min_hours or (own_n is not None and own_n < 2 * min_n):
            return 'low'
        return 'high'

    @api.model
    def _judge(self, own_value, typical, size, excess, material):
        if typical > 0 and own_value >= typical * 1.5 and excess >= material:
            return 'gap'
        if own_value <= typical * 0.67 and -excess >= material and (typical > 0 or own_value > 0):
            return 'strength'
        return 'neutral'

    @api.model
    def _crew_rows(self, common, employee, crew, min_hours, min_stops, limits):
        own = crew[employee]
        hours = own['run_sec'] / 3600.0
        rows = []
        size = len(crew)

        def per_hour(item, amount):
            return amount / (item['run_sec'] / 3600.0)

        def total_stops(item):
            return sum(count for count, _seconds in item['stops'].values())

        def total_minutes(item):
            return sum(seconds for _count, seconds in item['stops'].values()) / 60.0

        overall = [
            ('stops', lambda item: per_hour(item, total_stops(item)), limits['stops'], total_stops),
            ('downtime', lambda item: per_hour(item, total_minutes(item)), limits['minutes'], total_stops),
        ]
        for metric, measure, material, cases in overall:
            values = {other: measure(item) for other, item in crew.items()}
            typical = median(list(values.values()))
            excess = (values[employee] - typical) * hours
            verdict = self._judge(values[employee], typical, size, excess, material) if size >= 2 else 'neutral'
            rows.append(dict(common, metric=metric, own_value=round(values[employee], 2), peer_value=round(typical, 2),
                             own_n=cases(own), peer_n=size, excess=round(excess, 1), verdict=verdict,
                             confidence=self._confidence(hours, min_hours)))
        outputs = {other: item['good'] / item['ideal'] * 100.0 for other, item in crew.items() if item['ideal'] > 0}
        if employee in outputs and len(outputs) >= 2:
            typical = median(list(outputs.values()))
            lost = (typical - outputs[employee]) / 100.0 * own['ideal']
            verdict = 'neutral'
            if lost >= limits['pieces'] and outputs[employee] <= typical - 5.0:
                verdict = 'gap'
            elif -lost >= limits['pieces'] and outputs[employee] >= typical + 5.0:
                verdict = 'strength'
            rows.append(dict(common, metric='output', own_value=round(outputs[employee], 1),
                             peer_value=round(typical, 1), own_n=0, peer_n=len(outputs), excess=round(lost),
                             verdict=verdict, confidence=self._confidence(hours, min_hours)))
        if size < 2:
            return rows
        events = self.env['mes.event'].sudo()
        counts = self.env['mes.counts'].sudo()
        losses = set()
        for item in crew.values():
            losses |= set(item['stops'])
        for loss_id in losses:
            name = events.browse(loss_id).complete_name
            averages = {other: item['stops'][loss_id][1] / item['stops'][loss_id][0] / 60.0
                        for other, item in crew.items()
                        if item['stops'].get(loss_id, (0, 0.0))[0] >= min_stops}
            own_count = own['stops'].get(loss_id, (0, 0.0))[0]
            if employee in averages and len(averages) >= 2:
                typical = median(list(averages.values()))
                excess = (averages[employee] - typical) * own_count
                verdict = self._judge(averages[employee], typical, len(averages), excess, limits['minutes'])
                if verdict != 'neutral':
                    rows.append(dict(common, metric='recovery', subject=name, loss_id=loss_id,
                                     own_value=round(averages[employee], 1), peer_value=round(typical, 1),
                                     own_n=own_count, peer_n=len(averages), excess=round(excess, 1),
                                     verdict=verdict,
                                     confidence=self._confidence(hours, min_hours, own_count, min_stops)))
            rates = {other: per_hour(item, item['stops'].get(loss_id, (0, 0.0))[0]) for other, item in crew.items()}
            seen = sum(item['stops'].get(loss_id, (0, 0.0))[0] for item in crew.values())
            if seen >= min_stops * size:
                typical = median(list(rates.values()))
                excess = (rates[employee] - typical) * hours
                verdict = self._judge(rates[employee], typical, size, excess, limits['stops'])
                if verdict != 'neutral':
                    rows.append(dict(common, metric='frequency', subject=name, loss_id=loss_id,
                                     own_value=round(rates[employee], 2), peer_value=round(typical, 2),
                                     own_n=own_count, peer_n=size, excess=round(excess, 1), verdict=verdict,
                                     confidence=self._confidence(hours, min_hours, seen, min_stops * size)))
        wastes = set()
        for item in crew.values():
            wastes |= set(item['waste'])
        for count_id in wastes:
            rates = {other: per_hour(item, item['waste'].get(count_id, 0.0)) for other, item in crew.items()}
            typical = median(list(rates.values()))
            excess = (rates[employee] - typical) * hours
            verdict = self._judge(rates[employee], typical, size, excess, limits['pieces'])
            if verdict != 'neutral':
                rows.append(dict(common, metric='waste', subject=counts.browse(count_id).complete_name,
                                 count_id=count_id, own_value=round(rates[employee], 1), peer_value=round(typical, 1),
                                 own_n=round(own['waste'].get(count_id, 0.0)), peer_n=size, excess=round(excess),
                                 verdict=verdict, confidence=self._confidence(hours, min_hours)))
        return rows

    @api.model
    def _unique_rows(self, company, base):
        since = fields.Datetime.now() - timedelta(days=UNIQUE_DAYS)
        actions = self.env['mes.action'].sudo().search([
            ('moment', '>=', since), ('employee_id', '!=', False), ('action_type', 'not in', ('note', 'pm')),
            ('review_state', '!=', 'wrong'), ('machine_id.company_id', '=', company.id)])
        groups = {}
        for action in actions:
            groups.setdefault((action.action_type, action.target_key), []).append(action)
        rows = []
        type_labels = dict(self.env['mes.action']._fields['action_type']._description_selection(self.env))
        for (action_type, target_key), members in groups.items():
            people = {action.employee_id for action in members}
            if len(people) != 1 or target_key == 'unknown':
                continue
            employee = members[0].employee_id
            durable = sum(1 for action in members if action.durability == 'durable')
            rows.append(dict(base, employee_id=employee.id, machine_id=members[0].machine_id.id, metric='unique',
                             subject='%s · %s' % (type_labels.get(action_type, action_type), members[0].target_label),
                             own_n=len(members), peer_n=0, own_value=durable, peer_value=0.0, excess=0.0,
                             verdict='unique', confidence='high' if len(members) >= 2 else 'low'))
        return rows
