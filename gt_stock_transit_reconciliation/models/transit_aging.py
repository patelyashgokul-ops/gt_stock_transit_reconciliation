from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from .aging import bucket, elapsed, deadline_status, utc


DEADLINES = [(x, label) for x, label in [
    ('no_policy', 'No applicable policy'), ('not_dispatched', 'Not dispatched'),
    ('within', 'Within expected duration'), ('approaching', 'Approaching deadline'),
    ('overdue', 'Overdue'), ('possibly_overdue', 'Possibly overdue'),
    ('completed_on_time', 'Completed on time'), ('completed_late', 'Completed late'),
    ('completion_uncertain', 'Completion timing uncertain')]]


class PolicySnapshot(models.Model):
    _name = 'gt.transit.policy.snapshot'
    _description = 'Dispatch deadline commitment'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='reconciliation_id.company_id', store=True, index=True)
    link_id = fields.Many2one('gt.transit.move.link', required=True, check_company=True, ondelete='restrict')
    policy_id = fields.Many2one('gt.transit.route.policy', required=True, check_company=True, ondelete='restrict')
    policy_revision = fields.Integer(required=True)
    duration_hours = fields.Float(required=True)
    warning_hours = fields.Float()
    responsible_id = fields.Many2one('res.users')
    captured_at = fields.Datetime(required=True)
    dispatch_at = fields.Datetime(required=True)
    expected_at = fields.Datetime(required=True, index=True)
    original_expected_at = fields.Datetime(readonly=True)
    historical_review = fields.Boolean()
    ever_overdue = fields.Boolean(readonly=True)
    _link_unique = models.Constraint('UNIQUE(link_id)', 'One original commitment per dispatch contribution.')


class Journey(models.Model):
    _inherit = 'gt.transit.reconciliation'
    policy_snapshot_ids = fields.One2many('gt.transit.policy.snapshot', 'reconciliation_id')
    aging_calculated_at = fields.Datetime(readonly=True)
    aging_warning = fields.Text(readonly=True)
    aging_details = fields.Json(readonly=True, help='Per-product dispatch quantities with proven remaining bounds; no assumed FIFO.')
    latest_dispatch_at = fields.Datetime(readonly=True)
    oldest_outstanding_at = fields.Datetime(readonly=True)
    completion_at = fields.Datetime(readonly=True)
    age_hours = fields.Float(aggregator=False, readonly=True, help='Oldest possible age when attribution is uncertain.')
    youngest_age_hours = fields.Float(aggregator=False, readonly=True)
    actual_duration_hours = fields.Float(aggregator=False, readonly=True)
    remaining_hours = fields.Float(aggregator=False, readonly=True)
    overdue_hours = fields.Float(aggregator=False, readonly=True, help='An oldest-possible bound when the deadline status is uncertain.')
    aging_confidence = fields.Selection([('exact', 'Attributable'), ('mixed', 'Partially attributable'),
        ('uncertain', 'Uncertain bound'), ('unknown', 'Unavailable')], readonly=True)
    aging_bucket = fields.Selection([(x, label) for x, label in [
        ('0_3', '0 to <3 days'), ('3_8', '3 to <8 days'), ('8_16', '8 to <16 days'),
        ('16_31', '16 to <31 days'), ('31_plus', '31 days and above'), ('unknown', 'Unknown or uncertain')]], readonly=True, index=True)
    deadline_status = fields.Selection(DEADLINES, readonly=True, index=True)
    discrepancy_count = fields.Integer(compute='_compute_case_counts')
    open_case_count = fields.Integer(compute='_compute_case_counts')

    @api.depends('discrepancy_ids.status')
    def _compute_case_counts(self):
        for journey in self:
            journey.discrepancy_count = len(journey.discrepancy_ids)
            journey.open_case_count = len(journey.discrepancy_ids.filtered(lambda c: c.status != 'resolved'))

    def _select_policy(self):
        self.ensure_one()
        return self.env['gt.transit.route.policy'].search([
            ('active', '=', True),
            ('company_id', '=', self.company_id.id), ('source_warehouse_id', '=', self.source_warehouse_id.id),
            ('destination_warehouse_id', '=', self.destination_warehouse_id.id),
            ('transit_location_id', '=', self.transit_location_id.id)], limit=2)

    def _refresh_aging(self, reference=None):
        """Caller owns company/source locks. Explicit timestamp supports deterministic tests."""
        self.ensure_one()
        self.env['gt.transit.engine']._authorize(self.company_id, self)
        reference = utc(fields.Datetime.to_datetime(reference) if isinstance(reference, str) else reference or fields.Datetime.now())
        links = self.move_link_ids.filtered('active')
        dispatches = links.filtered(lambda l: l.contribution_type == 'dispatch')
        receipts = links.filtered(lambda l: l.contribution_type == 'receipt')
        policy = self._select_policy()
        warning = []
        if len(policy) != 1:
            warning.append('Missing route policy.' if not policy else 'Conflicting active route policies; manager review required.')
        elif policy.responsible_id and self.responsible_id != policy.responsible_id:
            # Current operational owner may follow configuration. Historical
            # commitment owners and assigned investigators remain unchanged.
            self.sudo().write({'responsible_id': policy.responsible_id.id})
        by_link = {s.link_id.id: s for s in self.policy_snapshot_ids}
        for link in dispatches:
            if link.id not in by_link and len(policy) == 1:
                snap = self.env['gt.transit.policy.snapshot'].sudo().with_context({}).create({
                    'reconciliation_id': self.id, 'link_id': link.id, 'policy_id': policy.id,
                    'policy_revision': policy.revision, 'duration_hours': policy.duration_hours,
                    'warning_hours': policy.warning_hours, 'responsible_id': policy.responsible_id.id,
                    'captured_at': reference, 'dispatch_at': link.movement_at,
                    'expected_at': link.movement_at + timedelta(hours=policy.duration_hours),
                    'original_expected_at': link.movement_at + timedelta(hours=policy.duration_hours),
                    'historical_review': policy.write_date > link.movement_at})
                by_link[link.id] = snap.with_env(self.env)
        outstanding_links = self.env['gt.transit.move.link']
        exact, uncertain = [], []
        details = []
        for line in self.line_ids:
            if line.uom_id.compare(line.outstanding, 0) <= 0:
                continue
            candidates = dispatches.filtered(lambda l: l.line_id == line)
            capacities = {}
            for candidate in candidates:
                capacities[candidate.move_id.id] = capacities.get(candidate.move_id.id, 0) + candidate.normalized_quantity
            unknown_consumption = 0
            anomalous = line.ambiguous
            for link in links.filtered(lambda l: l.line_id == line and l.contribution_type != 'dispatch'):
                if link.contribution_type == 'dispatch_reversal':
                    origins = link.move_id.origin_returned_move_id
                    consumed = link.normalized_quantity
                else:
                    receipt = link.move_id.origin_returned_move_id if link.contribution_type == 'receipt_reversal' else link.move_id
                    origins = receipt.move_orig_ids
                    consumed = -link.normalized_quantity if link.contribution_type == 'receipt_reversal' else link.normalized_quantity
                targets = origins.filtered(lambda m: m.id in capacities)
                if len(origins) == len(targets) == 1:
                    capacities[targets.id] -= consumed
                elif len(capacities) == 1:
                    # A single dispatch timestamp for this identity is sufficient
                    # even if intermediate staging prevents direct move ancestry.
                    capacities[next(iter(capacities))] -= consumed
                else:
                    unknown_consumption += consumed
            if unknown_consumption < 0 or any(q < 0 for q in capacities.values()):
                anomalous = True
            if line.uom_id.compare(sum(capacities.values()) - unknown_consumption, line.outstanding):
                anomalous = True
                warning.append('Outstanding attribution capacities disagree with source totals; review required.')
            for move_id, capacity in capacities.items():
                contributions = candidates.filtered(lambda l: l.move_id.id == move_id)
                stamp = contributions[0].movement_at
                upper = max(min(capacity, line.outstanding), 0)
                lower = min(max(capacity - max(unknown_consumption, 0), 0), upper) if not anomalous else 0
                if upper <= 0:
                    continue
                outstanding_links |= contributions
                target = uncertain if anomalous or line.uom_id.compare(lower, upper) else exact
                target.append(stamp)
                if lower > 0 and lower < upper:
                    exact.append(stamp)
                details.append({'line': line.id, 'move': move_id, 'dispatch_at': str(stamp),
                    'remaining_min': lower, 'remaining_max': upper, 'uom': line.uom_id.id,
                    'confidence': 'exact' if not anomalous and not line.uom_id.compare(lower, upper) else 'uncertain'})
        times = exact + uncertain
        completed = bool(dispatches) and not any(l.outstanding > 0 for l in self.line_ids)
        completion_events = links.filtered(lambda l: l.contribution_type != 'dispatch')
        completed_at = max(completion_events.mapped('movement_at'), default=False) if completed else False
        chronology = any(l.movement_at > reference for l in links) or bool(receipts and dispatches and
            min(receipts.mapped('movement_at')) < min(dispatches.mapped('movement_at')))
        chronology |= any(link.movement_at < origin.date for link in links
            for origin in (link.move_id.origin_returned_move_id | link.move_id.move_orig_ids)
            if origin.state == 'done')
        if any(s.dispatch_at != s.link_id.movement_at for s in by_link.values()):
            warning.append('Dispatch timestamp changed after commitment capture; review original snapshot.')
        if chronology:
            warning.append('Future source timestamp or inconsistent dispatch/receipt chronology; review required.')
        confidence = 'mixed' if exact and uncertain else 'uncertain' if uncertain else 'exact' if times or completed else 'unknown'
        if completed and (len(set(dispatches.mapped('movement_at'))) > 1 or
                          any(l.excess > 0 or l.ambiguous for l in self.line_ids)):
            confidence = 'uncertain'
        if chronology:
            confidence = 'uncertain'
        relevant = dispatches if completed else outstanding_links
        snaps = [by_link.get(l.id) for l in relevant]
        deadlines = [s.expected_at if s else False for s in snaps]
        groups = {}
        for link, snap in zip(relevant, snaps):
            groups.setdefault((link.line_id.id, link.move_id.id), []).append(snap)
        differing_deadlines = len(set(d for d in deadlines if d)) > 1
        if completed and differing_deadlines:
            confidence = 'uncertain'
        expected = min((d for d in deadlines if d), default=False) if deadlines and all(deadlines) else False
        deadline_uncertain = confidence != 'exact' or any(
            len({s.expected_at if s else False for s in group}) > 1 for group in groups.values())
        status = deadline_status(reference, deadlines, 0, dispatched=bool(dispatches),
            uncertain=deadline_uncertain, completed=completed, completion=completed_at)
        if status in ('within', 'approaching'):
            status = 'approaching' if any(s and reference >= s.expected_at - timedelta(hours=s.warning_hours)
                                          for s in snaps) else 'within'
        proven_groups = {(d['line'], d['move']) for d in details if d['remaining_min'] > 0} if not chronology else set()
        late_groups = {key for key, group in groups.items() if key in proven_groups and
                       all(s and reference > s.expected_at for s in group)}
        if not completed:
            if late_groups:
                status = 'overdue'
            elif any(s and reference > s.expected_at for s in snaps):
                status = 'possibly_overdue'
        # Never label a merely possible delay as proven historical lateness.
        for key, group in groups.items():
            if len(group) == 1 and group[0] and not group[0].ever_overdue and (
                    key in late_groups or (len(snaps) == 1 and status == 'completed_late')):
                group[0].sudo().write({'ever_overdue': True})
        age = max((elapsed(t, reference) for t in times), default=0)
        vals = {'aging_calculated_at': reference, 'aging_warning': '\n'.join(warning),
            'aging_details': details,
            'latest_dispatch_at': max(dispatches.mapped('movement_at'), default=False),
            'oldest_outstanding_at': min(times, default=False), 'completion_at': completed_at,
            'age_hours': age, 'youngest_age_hours': min((elapsed(t, reference) for t in times), default=0),
            'actual_duration_hours': elapsed(min(dispatches.mapped('movement_at')), completed_at) if completed_at else 0,
            'remaining_hours': (expected - reference).total_seconds() / 3600 if expected and not completed else 0,
            'overdue_hours': max((elapsed(max(s.expected_at for s in groups[key]), reference) for key in late_groups), default=0)
                if late_groups else elapsed(expected, completed_at or reference) if expected else 0,
            'aging_confidence': confidence, 'aging_bucket': bucket(age if times else None, confidence != 'exact'),
            'expected_arrival_at': expected, 'deadline_status': status}
        changed = {name: value for name, value in vals.items() if self[name] != value}
        if changed:
            self.sudo().write(changed)
        return vals

    def action_refresh_aging(self):
        for journey in self.sorted('id'):
            journey.action_refresh()
        return True

    def action_cases(self):
        self.ensure_one()
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.discrepancy', 'view_mode': 'list,form',
                'domain': [('reconciliation_id', '=', self.id)], 'context': {'default_reconciliation_id': self.id}}

    def action_audit(self):
        self.ensure_one()
        self.env['gt.transit.engine']._authorize(self.company_id, self)
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.audit', 'view_mode': 'list,form',
                'domain': [('reconciliation_id', '=', self.id)]}

    def action_revise_deadline(self):
        self.ensure_one()
        self.env['gt.transit.engine']._authorize(self.company_id, self)
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.deadline.wizard', 'view_mode': 'form',
                'target': 'new', 'context': {'default_reconciliation_id': self.id}}


class DeadlineWizard(models.TransientModel):
    _name = 'gt.transit.deadline.wizard'
    _description = 'Justified deadline revision'
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', required=True)
    snapshot_id = fields.Many2one('gt.transit.policy.snapshot', required=True)
    expected_at = fields.Datetime(required=True)
    justification = fields.Text(required=True)

    def action_apply(self):
        self.ensure_one()
        journey = self.reconciliation_id
        engine = self.env['gt.transit.engine']
        engine._authorize(journey.company_id, journey)
        with self.env.cr.savepoint():
            engine._lock(journey.company_id)
            journey.action_refresh()
            snapshot = self.snapshot_id
            snapshot.check_access('read')
            if snapshot.reconciliation_id != journey or not (self.justification or '').strip():
                raise ValidationError('Select a commitment from this journey and provide justification.')
            old = snapshot.expected_at
            if self.expected_at < snapshot.dispatch_at or self.expected_at == old:
                raise ValidationError('Revised deadline must follow dispatch and differ from the previous deadline.')
            snapshot.sudo().write({'expected_at': self.expected_at})
            self.env['gt.transit.audit']._record_event(journey, 'deadline_revision', self.justification, str(old), str(self.expected_at))
            journey._refresh_aging()
        return {'type': 'ir.actions.act_window_close'}


class Engine(models.AbstractModel):
    _inherit = 'gt.transit.engine'

    def _calculate(self, journey, moves, dispatches, graph_anchors):
        result = super()._calculate(journey, moves, dispatches, graph_anchors)
        journey._refresh_aging()
        self.env['gt.transit.discrepancy']._consume_findings(journey)
        return result
