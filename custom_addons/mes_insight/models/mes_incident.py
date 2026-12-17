from odoo import models, fields, api, _

from ..tools.insight_math import text_targets

KINDS = [
    ('stop', 'Stops'),
    ('waste', 'Waste Count'),
    ('unaccounted', 'Unaccounted Loss'),
]
LEVELS = [
    ('improved', 'Improved'),
    ('normal', 'Normal'),
    ('warning', 'Warning'),
    ('new', 'New Problem'),
    ('critical', 'Critical'),
]


def incident_key(kind, subject_id):
    return '%s:%s' % (kind, subject_id or 0)


class MesIncident(models.Model):
    _name = 'mes.incident'
    _description = 'Recurring Machine Problem'
    _order = 'last_start desc, id desc'

    name = fields.Char(string='Problem', compute='_compute_name', store=True)
    machine_id = fields.Many2one('mrp.workcenter', string='Machine', required=True, index=True,
                                 ondelete='cascade')
    company_id = fields.Many2one(related='machine_id.company_id', store=True, string='Company')
    kind = fields.Selection(KINDS, string='Kind', required=True)
    key = fields.Char(string='Key', required=True, index=True)
    loss_id = fields.Many2one('mes.event', string='Stop Reason', ondelete='cascade')
    count_id = fields.Many2one('mes.counts', string='Waste Count', ondelete='cascade')
    part_id = fields.Many2one('mes.part', string='Part', compute='_compute_targets', store=True)
    piece_id = fields.Many2one('mes.piece', string='Piece', compute='_compute_targets', store=True)
    wheel = fields.Integer(string='Wheel', compute='_compute_targets', store=True)
    module = fields.Integer(string='Module', compute='_compute_targets', store=True)
    episode_ids = fields.One2many('mes.incident.episode', 'incident_id', string='Occurrences')
    episode_count = fields.Integer(string='Times Occurred', compute='_compute_episode_stats', store=True)
    state = fields.Selection([('open', 'Ongoing'), ('closed', 'Solved')], string='Status',
                             compute='_compute_episode_stats', store=True)
    last_start = fields.Datetime(string='Last Started', compute='_compute_episode_stats', store=True)
    action_count = fields.Integer(string='Fix Attempts', compute='_compute_action_count')

    _sql_constraints = [
        ('machine_key_uniq', 'unique(machine_id, key)', 'This problem is already listed for the machine.'),
    ]

    @api.depends('machine_id.name', 'kind', 'loss_id.complete_name', 'count_id.complete_name')
    def _compute_name(self):
        kinds = dict(KINDS)
        for incident in self:
            subject = incident.loss_id.complete_name or incident.count_id.complete_name or kinds.get(incident.kind)
            incident.name = '%s · %s' % (incident.machine_id.name or '', subject or '')

    @api.depends('count_id.part_id', 'count_id.piece_id', 'count_id.wheel', 'count_id.module',
                 'loss_id.part_id', 'loss_id.piece_id')
    def _compute_targets(self):
        for incident in self:
            subject = incident.count_id or incident.loss_id
            incident.part_id = subject.part_id if subject else False
            incident.piece_id = subject.piece_id if subject else False
            parsed = text_targets(incident.count_id.name or '') if incident.count_id else {'wheel': 0, 'module': 0}
            incident.wheel = incident.count_id.wheel or parsed['wheel']
            incident.module = incident.count_id.module or (parsed['module'] if incident.wheel else 0)

    @api.depends('episode_ids.state', 'episode_ids.date_start', 'episode_ids.active')
    def _compute_episode_stats(self):
        for incident in self:
            episodes = incident.episode_ids.sorted('date_start')
            incident.episode_count = len(episodes)
            incident.last_start = episodes[-1:].date_start
            incident.state = 'open' if episodes.filtered(lambda episode: episode.state == 'open') else 'closed'

    def _compute_action_count(self):
        links = self.env['mes.action.link'].read_group(
            [('episode_id.incident_id', 'in', self.ids), ('is_primary', '=', True)],
            ['incident_id'], ['incident_id'])
        totals = {row['incident_id'][0]: row['incident_id_count'] for row in links if row['incident_id']}
        for incident in self:
            incident.action_count = totals.get(incident.id, 0)

    def _subject(self):
        self.ensure_one()
        return {
            'count': self.count_id.id or None,
            'event': self.loss_id.id or None,
            'part': self.part_id.id or None,
            'piece': self.piece_id.id or None,
            'wheel': self.wheel or None,
            'module': self.module or None,
        }

    def action_open_actions(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _("Fix Attempts"),
            'res_model': 'mes.action.link',
            'view_mode': 'tree,form',
            'domain': [('episode_id.incident_id', '=', self.id)],
        }


class MesIncidentEpisode(models.Model):
    _name = 'mes.incident.episode'
    _description = 'Period When A Problem Was Active'
    _order = 'date_start desc, id desc'

    incident_id = fields.Many2one('mes.incident', string='Problem', required=True, ondelete='cascade',
                                  index=True)
    machine_id = fields.Many2one(related='incident_id.machine_id', store=True, string='Machine')
    company_id = fields.Many2one(related='incident_id.company_id', store=True, string='Company', index=True)
    kind = fields.Selection(related='incident_id.kind', store=True, string='Kind')
    active = fields.Boolean(default=True, index=True)
    superseded_at = fields.Datetime(
        string='Superseded', readonly=True,
        help="The history was replayed at this time and this occurrence was replaced by the new result. It is "
             "kept to show what was known before.")
    sequence_no = fields.Integer(string='Occurrence', help="1 for the first time the problem appeared, "
                                                            "2 when it came back, and so on.")
    state = fields.Selection([('open', 'Ongoing'), ('closed', 'Solved')], string='Status', default='open',
                             required=True, index=True)
    date_start = fields.Datetime(string='Started', required=True, index=True)
    date_end = fields.Datetime(
        string='Back To Normal', index=True,
        help="Start of the first shift of the normal streak that closed the episode.")
    closed_at = fields.Datetime(string='Closed', help="End of the shift that completed the normal streak.")
    start_performance_id = fields.Many2one('mes.machine.performance', string='First Shift', ondelete='set null')
    peak_performance_id = fields.Many2one('mes.machine.performance', string='Worst Shift', ondelete='set null')
    peak_level = fields.Selection(LEVELS, string='Worst Severity')
    peak_z = fields.Float(string='Worst Z-Score')
    peak_excess = fields.Float(string='Worst Excess', help="Extra downtime minutes or extra pieces in the "
                                                           "worst shift.")
    bad_shifts = fields.Integer(string='Shifts Out Of Norm')
    normal_streak = fields.Integer(string='Normal Shifts In A Row')
    baseline = fields.Text(string='Usual Level At Start', readonly=True,
                           help="The usual level when the episode started. The episode is judged against it "
                                "until it closes, so a long problem does not become the new normal.")
    previous_id = fields.Many2one('mes.incident.episode', string='Previous Occurrence', ondelete='set null')
    days_since_previous = fields.Float(string='Days Since Previous')
    observation_ids = fields.One2many('mes.incident.observation', 'episode_id', string='Shifts')
    link_ids = fields.One2many('mes.action.link', 'episode_id', string='Fix Attempts')

    def _compute_display_name(self):
        for episode in self:
            episode.display_name = '%s #%s' % (episode.incident_id.name or '', episode.sequence_no or 1)


class MesIncidentObservation(models.Model):
    _name = 'mes.incident.observation'
    _description = 'Shift Result Of A Problem Metric'
    _order = 'window_start desc, id desc'

    performance_id = fields.Many2one('mes.machine.performance', string='Shift Report', required=True,
                                     ondelete='cascade', index=True)
    machine_id = fields.Many2one('mrp.workcenter', string='Machine', required=True, index=True)
    company_id = fields.Many2one(related='machine_id.company_id', store=True, string='Company', index=True)
    active = fields.Boolean(default=True, index=True)
    superseded_at = fields.Datetime(string='Superseded', readonly=True)
    shift_id = fields.Many2one('mes.shift', string='Shift')
    shift_date = fields.Date(string='Shift Date', index=True)
    window_start = fields.Datetime(string='Shift Start', index=True)
    window_end = fields.Datetime(string='Shift End')
    incident_id = fields.Many2one('mes.incident', string='Problem', required=True, ondelete='cascade',
                                  index=True)
    episode_id = fields.Many2one('mes.incident.episode', string='Episode', ondelete='set null', index=True)
    kind = fields.Selection(KINDS, string='Kind', required=True)
    runtime_hours = fields.Float(string='Runtime (h)', group_operator=False)
    sample_count = fields.Integer(string='Comparable Shifts', group_operator=False)
    stops_per_hour = fields.Float(string='Stops / Run Hour', group_operator=False)
    stops_per_hour_base = fields.Float(string='Stops / Run Hour (Usual)', group_operator=False)
    downtime_pct = fields.Float(string='Downtime %', group_operator=False)
    downtime_pct_base = fields.Float(string='Downtime % (Usual)', group_operator=False)
    rate = fields.Float(string='Pieces / Run Hour', group_operator=False)
    rate_base = fields.Float(string='Pieces / Run Hour (Usual)', group_operator=False)
    excess_minutes = fields.Float(string='Extra Downtime (min)')
    excess_stops = fields.Float(string='Extra Stops')
    excess_pieces = fields.Float(string='Extra Pieces')
    z_score = fields.Float(string='Z-Score', group_operator='max')
    level = fields.Selection(LEVELS, string='Severity', required=True, index=True)
