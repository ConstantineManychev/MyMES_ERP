from odoo import models, fields, api, _

ACTION_TYPES = [
    ('clean', 'Clean'),
    ('adjust', 'Adjust'),
    ('replace', 'Replace'),
    ('format_change', 'Format Change'),
    ('reset', 'Reset'),
    ('pm', 'Planned Maintenance'),
    ('other', 'Other Fix'),
    ('note', 'Observation Only'),
]
SOURCES = [
    ('maintainx', 'MaintainX Task'),
    ('help', 'Help Request'),
    ('alarm', 'Stop Comment'),
    ('component', 'Part Replacement'),
    ('pm', 'Planned Maintenance'),
]
REVIEW = [
    ('auto', 'Not Reviewed'),
    ('confirmed', 'Confirmed'),
    ('wrong', 'Wrong'),
]
EFFECTS = [
    ('confirmed', 'Helped'),
    ('no_effect', 'No Effect'),
    ('not_active', 'Problem Not Active Before'),
    ('no_data', 'Not Enough Data'),
    ('pending', 'Waiting For Data'),
]
DURABILITY = [
    ('durable', 'Durable'),
    ('temporary', 'Temporary'),
    ('no_effect', 'No Effect'),
    ('pending', 'Too Early'),
]
SOURCE_MODELS = [
    ('mes.task', 'Task'),
    ('mes.machine.performance', 'Shift Report'),
    ('mes.machine.component', 'Installed Component'),
    ('mes.planned.downtime', 'Planned Downtime'),
]


class MesAction(models.Model):
    _name = 'mes.action'
    _description = 'Repair Or Adjustment Done On A Machine'
    _order = 'moment desc, id desc'

    name = fields.Char(string='What Was Done', required=True)
    machine_id = fields.Many2one('mrp.workcenter', string='Machine', required=True, index=True,
                                 ondelete='cascade')
    company_id = fields.Many2one(related='machine_id.company_id', store=True, string='Company')
    moment = fields.Datetime(string='Done At', required=True, index=True)
    moment_known = fields.Boolean(
        string='Time From Text', help="The time was taken from the comment that describes the work. "
                                      "Otherwise it is the time of the task or report.")
    action_type = fields.Selection(ACTION_TYPES, string='Type', required=True, default='other', index=True)
    count_id = fields.Many2one('mes.counts', string='Count', ondelete='set null')
    event_id = fields.Many2one('mes.event', string='Stop Reason', ondelete='set null')
    part_id = fields.Many2one('mes.part', string='Part', ondelete='set null')
    piece_id = fields.Many2one('mes.piece', string='Piece', ondelete='set null')
    wheel = fields.Integer(string='Wheel')
    module = fields.Integer(string='Module')
    target_label = fields.Char(string='Target', compute='_compute_target_label', store=True)
    target_key = fields.Char(string='Target Key', compute='_compute_target_label', store=True, index=True)
    employee_id = fields.Many2one('hr.employee', string='Done By', ondelete='set null', index=True)
    source = fields.Selection(SOURCES, string='Source', required=True, index=True)
    source_ref = fields.Reference(SOURCE_MODELS, string='Source Record')
    source_key = fields.Char(string='Source Key', required=True, index=True)
    source_hash = fields.Char(string='Source Version')
    evidence = fields.Text(string='Evidence', help="The text the fix was read from.")
    origin = fields.Selection([('rule', 'Structured Data'), ('ai', 'AI')], string='Read By', required=True,
                              default='rule')
    confidence = fields.Float(string='Confidence', group_operator='avg')
    llm_run_id = fields.Many2one('mes.llm.run', string='AI Call', ondelete='set null')
    review_state = fields.Selection(REVIEW, string='Review', default='auto', required=True, index=True)
    link_ids = fields.One2many('mes.action.link', 'action_id', string='Linked Problems')
    primary_link_id = fields.Many2one('mes.action.link', string='Linked Problem', compute='_compute_primary',
                                      store=True)
    effect = fields.Selection(string='Effect', related='primary_link_id.effect', store=True)
    durability = fields.Selection(string='Durability', related='primary_link_id.durability', store=True)

    @api.depends('count_id', 'event_id', 'part_id', 'piece_id', 'wheel', 'module')
    def _compute_target_label(self):
        for action in self:
            parts, keys = [], []
            if action.count_id:
                parts.append(action.count_id.complete_name)
                keys.append('c%s' % action.count_id.id)
            if action.event_id:
                parts.append(action.event_id.complete_name)
                keys.append('e%s' % action.event_id.id)
            if action.part_id:
                parts.append(action.part_id.name)
                keys.append('p%s' % action.part_id.id)
            if action.piece_id:
                parts.append(action.piece_id.name)
                keys.append('pc%s' % action.piece_id.id)
            if action.wheel:
                parts.append(_("Wheel %s", action.wheel))
                keys.append('w%s' % action.wheel)
            if action.module:
                parts.append(_("Module %s", action.module))
                keys.append('m%s' % action.module)
            action.target_label = ' · '.join(parts) or _("Not Identified")
            action.target_key = '-'.join(keys) or 'unknown'

    @api.depends('link_ids.is_primary')
    def _compute_primary(self):
        for action in self:
            action.primary_link_id = action.link_ids.filtered('is_primary')[:1]

    def _targets(self):
        self.ensure_one()
        return {
            'count': self.count_id.id or None,
            'event': self.event_id.id or None,
            'part': self.part_id.id or None,
            'piece': self.piece_id.id or None,
            'wheel': self.wheel or None,
            'module': self.module or None,
            'moment': self.moment,
        }

    def action_confirm(self):
        self.write({'review_state': 'confirmed'})

    def action_mark_wrong(self):
        self.write({'review_state': 'wrong'})
        self.link_ids.write({'is_primary': False})


class MesActionLink(models.Model):
    _name = 'mes.action.link'
    _description = 'Fix Linked To A Problem'
    _order = 'score desc, id desc'

    action_id = fields.Many2one('mes.action', string='Fix', required=True, ondelete='cascade', index=True)
    episode_id = fields.Many2one('mes.incident.episode', string='Episode', required=True, ondelete='cascade',
                                 index=True)
    incident_id = fields.Many2one(related='episode_id.incident_id', store=True, string='Problem', index=True)
    machine_id = fields.Many2one(related='action_id.machine_id', store=True, string='Machine')
    company_id = fields.Many2one(related='action_id.company_id', store=True, string='Company', index=True)
    action_type = fields.Selection(related='action_id.action_type', store=True, string='Type')
    moment = fields.Datetime(related='action_id.moment', store=True, string='Done At')
    employee_id = fields.Many2one(related='action_id.employee_id', store=True, string='Done By')
    active = fields.Boolean(default=True, index=True)
    superseded_at = fields.Datetime(string='Superseded', readonly=True,
                                    help="Replaced when the history was replayed.")
    score = fields.Float(string='Match', group_operator='avg')
    target_score = fields.Float(string='Target Match', group_operator='avg')
    time_score = fields.Float(string='Time Match', group_operator='avg')
    is_primary = fields.Boolean(string='Best Match', index=True)
    review_state = fields.Selection(REVIEW, string='Review', default='auto', required=True)
    effect = fields.Selection(EFFECTS, string='Effect')
    durability = fields.Selection(DURABILITY, string='Durability')
    rate_before = fields.Float(string='Rate Before', group_operator=False)
    rate_after = fields.Float(string='Rate After', group_operator=False)
    rate_normal = fields.Float(string='Normal Up To', group_operator=False,
                               help="The top of the usual level before the problem; above it the problem shows.")
    rate_unit = fields.Char(string='Unit')
    run_days = fields.Float(string='Run Days Without Return', group_operator='avg')
    returned_episode_id = fields.Many2one('mes.incident.episode', string='Came Back As', ondelete='set null')

    _sql_constraints = [
        ('action_episode_uniq', 'unique(action_id, episode_id)', 'This fix is already linked to the episode.'),
    ]

    def action_confirm(self):
        for link in self:
            link.action_id.link_ids.filtered(lambda other: other != link).write({'is_primary': False})
            link.write({'review_state': 'confirmed', 'is_primary': True})
        self.mapped('action_id').write({'review_state': 'confirmed'})

    def action_mark_wrong(self):
        self.write({'review_state': 'wrong', 'is_primary': False})
        self.env['mes.insight.engine'].sudo()._pick_primary(self.mapped('action_id'))


class MesFixStat(models.Model):
    _name = 'mes.fix.stat'
    _description = 'How Well Each Kind Of Fix Worked'
    _order = 'attempts desc, durable_share desc'

    machine_id = fields.Many2one('mrp.workcenter', string='Machine', index=True, ondelete='cascade')
    company_id = fields.Many2one(related='machine_id.company_id', store=True, string='Company', index=True)
    incident_id = fields.Many2one('mes.incident', string='Problem', index=True, ondelete='cascade')
    target_label = fields.Char(string='Target')
    action_type = fields.Selection(ACTION_TYPES, string='Fix')
    attempts = fields.Integer(string='Times Done')
    durable = fields.Integer(string='Durable')
    temporary = fields.Integer(string='Temporary')
    no_effect = fields.Integer(string='No Effect')
    pending = fields.Integer(string='Too Early')
    durable_share = fields.Float(string='Durable Share (%)', group_operator='avg')
    median_days = fields.Float(string='Median Days Held', group_operator='avg')
    performers = fields.Char(string='Done By')
    last_done = fields.Datetime(string='Last Done')
