"""Administrative investigation only. No stock or accounting writes exist here."""
import json
import math

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from .reconciliation_engine import digest

GROUP = 'gt_stock_transit_reconciliation.group_'
RESOLUTIONS = [(x, x.replace('_', ' ').title()) for x in [
    'received_later', 'returned_to_source', 'documentation_correction', 'confirmed_damage',
    'confirmed_loss', 'matching_correction', 'administrative_acknowledgment', 'other']]
REVIEW_TYPES = {'overdue_transit', 'missing_movement_linkage', 'ambiguous_movement_attribution',
                'owner_mismatch', 'invalid_reversal', 'inconsistent_source_quantity'}
SOURCE_TYPES = {'shortage', 'excess_receipt', 'missing_lot', 'unexpected_lot', 'missing_serial', 'unexpected_serial'}
SCOPES = [('source', 'Recorded stock difference'), ('condition', 'Manually reported condition'), ('review', 'Nonquantity review')]


class Proposal(models.Model):
    _name = 'gt.transit.proposal'
    _description = 'Protected submission and independent review'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    case_id = fields.Many2one('gt.transit.discrepancy', required=True, check_company=True, ondelete='restrict', index=True)
    company_id = fields.Many2one(related='case_id.company_id', store=True, index=True)
    revision = fields.Integer(required=True)
    snapshot = fields.Json(required=True)
    source_revision = fields.Char(required=True, index=True)
    submitted_by = fields.Many2one('res.users', required=True)
    submitted_at = fields.Datetime(default=fields.Datetime.now, required=True)
    decision = fields.Selection([(x, x.title()) for x in ['pending', 'approved', 'rejected', 'withdrawn', 'invalidated']], default='pending', required=True)
    reviewed_by = fields.Many2one('res.users')
    reviewed_at = fields.Datetime()
    review_notes = fields.Text()
    approved_quantity = fields.Float(aggregator=False)
    reaffirmed_quantity = fields.Float(aggregator=False, readonly=True)
    validity = fields.Selection([('pending', 'Pending'), ('current', 'Current'), ('superseded', 'Superseded'),
                                 ('legacy', 'Legacy validity not captured')], default='legacy', required=True, readonly=True)
    superseded_at = fields.Datetime(readonly=True)


class Journey(models.Model):
    _inherit = 'gt.transit.reconciliation'
    workflow_source_digest = fields.Char(readonly=True)


class Case(models.Model):
    _inherit = 'gt.transit.discrepancy'
    detection_source = fields.Selection([('manual', 'Manual report'), ('engine', 'Reconciliation finding')], default='manual', readonly=True)
    finding_key = fields.Char(readonly=True, index=True)
    finding_id = fields.Many2one('gt.transit.finding', readonly=True, check_company=True, ondelete='restrict')
    severity = fields.Selection([(x, x.title()) for x in ['low', 'normal', 'high', 'critical']], default='normal', required=True, index=True)
    original_quantity = fields.Float(aggregator=False, readonly=True)
    source_revision_original = fields.Char(readonly=True)
    source_revision_current = fields.Char(readonly=True, index=True)
    material_digest = fields.Char(readonly=True)
    current_facts = fields.Json(readonly=True)
    original_facts = fields.Json(readonly=True)
    finding_present = fields.Boolean(default=True, readonly=True)
    case_revision = fields.Integer(default=1, readonly=True, aggregator=False)
    investigation_started_at = fields.Datetime(readonly=True)
    investigation_due = fields.Date(index=True)
    root_cause = fields.Text()
    investigation_notes = fields.Text()
    resolution_type = fields.Selection(RESOLUTIONS)
    proposed_quantity = fields.Float(aggregator=False)
    approved_quantity = fields.Float(aggregator=False, readonly=True, help='Historical administrative allocations; never deducted from physical stock.')
    active_approved_quantity = fields.Float(aggregator=False, readonly=True, string='Current approval on this case')
    allocation_pool = fields.Char(readonly=True)
    scope_kind = fields.Selection(SCOPES, default='review', required=True)
    manual_scope_quantity = fields.Float(aggregator=False, readonly=True, string='Current reported scope')
    scope_initialized = fields.Boolean(default=False, readonly=True)
    legacy_report = fields.Boolean(readonly=True, help='Original detection source facts were not captured by the earlier module version.')
    source_review_required = fields.Boolean(readonly=True, help='Earlier allocations remain historical until the changed source facts are reviewed.')
    remaining_quantity = fields.Float(aggregator=False, compute='_compute_quantities')
    actual_outstanding = fields.Float(aggregator=False, related='line_id.outstanding', readonly=True)
    product_id = fields.Many2one(related='line_id.product_id')
    lot_id = fields.Many2one(related='line_id.lot_id')
    source_warehouse_id = fields.Many2one(related='reconciliation_id.source_warehouse_id', store=True)
    destination_warehouse_id = fields.Many2one(related='reconciliation_id.destination_warehouse_id', store=True)
    deadline_status = fields.Selection(related='reconciliation_id.deadline_status', store=True, index=True)
    evidence_ids = fields.One2many('gt.transit.evidence', 'case_id')
    proposal_ids = fields.One2many('gt.transit.proposal', 'case_id')
    current_proposal_id = fields.Many2one('gt.transit.proposal', readonly=True, ondelete='restrict')
    stock_move_ids = fields.Many2many('stock.move', 'gt_transit_case_stock_rel', check_company=True)
    disposal_move_ids = fields.Many2many('stock.move', 'gt_transit_case_disposal_rel', check_company=True,
        help='References only: standard Inventory performs every disposal operation.')
    matching_link_id = fields.Many2one('gt.transit.move.link', check_company=True, ondelete='restrict')
    review_explanation = fields.Text(groups=GROUP + 'manager', help='Manager draft review notes; required for manual reopening.')
    damage_location = fields.Selection([(x, x.replace('_', ' ').title()) for x in ['destination', 'transit', 'uncertain', 'disposed']])
    discovery_date = fields.Date()
    damage_overlap = fields.Boolean(readonly=True)
    late_receipt_review = fields.Boolean(readonly=True, index=True)
    _finding_case_unique = models.UniqueIndex('(reconciliation_id, finding_key) WHERE finding_key IS NOT NULL')

    @api.depends('quantity', 'active_approved_quantity', 'source_review_required', 'scope_kind')
    def _compute_quantities(self):
        for case in self:
            case.remaining_quantity = max(case.quantity - case.active_approved_quantity, 0) if case.scope_kind != 'review' else 0

    def init(self):
        super().init()
        # One-time initialization preserves pre-Phase-3 report quantities. No
        # original source revision, evidence or approval is fabricated.
        self.env.cr.execute('''UPDATE gt_transit_discrepancy SET
            original_quantity=CASE WHEN original_facts IS NULL THEN quantity ELSE original_quantity END,
            manual_scope_quantity=CASE WHEN discrepancy_type IN ('damage','other') THEN quantity
                WHEN original_facts IS NULL THEN quantity ELSE original_quantity END,
            scope_kind=CASE WHEN discrepancy_type IN ('overdue_transit','missing_movement_linkage',
                'ambiguous_movement_attribution','owner_mismatch','invalid_reversal','inconsistent_source_quantity') THEN 'review'
                WHEN discrepancy_type='damage' OR (discrepancy_type='other' AND quantity>0) THEN 'condition'
                WHEN discrepancy_type='other' THEN 'review' ELSE 'source' END,
            active_approved_quantity=CASE WHEN source_review_required THEN 0 ELSE LEAST(COALESCE(approved_quantity,0),quantity) END,
            legacy_report=(original_facts IS NULL), scope_initialized=TRUE
            WHERE scope_initialized IS NOT TRUE''')
        self.env.cr.execute("""UPDATE gt_transit_discrepancy SET allocation_pool=CASE
            WHEN scope_kind='source' THEN 'stock' WHEN scope_kind='condition' THEN 'condition:' || discrepancy_type
            ELSE 'review' END WHERE allocation_pool IS NULL""")

    @api.model
    def _default_scope(self, kind, quantity):
        return 'review' if kind in REVIEW_TYPES or (kind == 'other' and not quantity) else 'condition' if kind in ('damage', 'other') else 'source'

    @api.onchange('discrepancy_type', 'quantity')
    def _onchange_report_scope(self):
        if not self._origin:
            self.scope_kind = self._default_scope(self.discrepancy_type, self.quantity)

    def _pool_name(self):
        return 'stock' if self.scope_kind == 'source' else 'condition:' + self.discrepancy_type if self.scope_kind == 'condition' else 'review'

    def _pool_others(self):
        return self.search([('reconciliation_id', '=', self.reconciliation_id.id), ('line_id', '=', self.line_id.id),
            ('allocation_pool', '=', self._pool_name()), ('active_approved_quantity', '>', 0), ('id', '!=', self.id)]) if self.line_id else self.browse()

    def _pool_capacity(self):
        if self.scope_kind == 'source':
            return max(self.line_id.outstanding, self.line_id.excess)
        return self.quantity

    def _scope_move_ids(self):
        links = self.reconciliation_id.move_link_ids.filtered(lambda link: link.active and link.line_id == self.line_id)
        if self.scope_kind == 'source' and self.line_id.outstanding > 0:
            return sorted({row['move'] for row in self.reconciliation_id.aging_details or []
                           if row['line'] == self.line_id.id and row['remaining_max'] > 0})
        if self.scope_kind == 'source':
            return links.filtered(lambda link: link.contribution_type == 'receipt').move_id.ids if self.line_id.excess else []
        return links.move_id.ids

    def _reaffirm_quantity(self, proposed):
        if not self.source_review_required or not self.quantity:
            return 0
        current_ids = set(self._scope_move_ids())
        historical = self.proposal_ids.filtered(lambda p: p.decision == 'approved' and
            p.snapshot.get('allocation_pool', 'stock') == self._pool_name())
        eligible = historical.filtered(lambda p: current_ids.intersection(p.snapshot.get('scope_move_ids') or
            [row[1] for row in p.snapshot.get('facts', {}).get('links', []) if row[4] == 'dispatch']))
        covered_ids = set().union(*(set(p.snapshot.get('scope_move_ids') or [row[1] for row in p.snapshot.get('facts', {}).get('links', [])
            if row[4] == 'dispatch']) for p in eligible)) if eligible else set()
        covered_capacity = self.quantity
        if self.scope_kind == 'source' and self.line_id.outstanding > 0:
            covered_capacity = sum(row['remaining_max'] for row in self.reconciliation_id.aging_details or []
                if row['line'] == self.line_id.id and row['move'] in covered_ids)
        available = sum(p.approved_quantity for p in eligible)
        pool_free = self._pool_capacity() - sum(self._pool_others().mapped('active_approved_quantity')) - self.active_approved_quantity - proposed
        return max(min(available, covered_capacity, self.quantity - self.active_approved_quantity - proposed, pool_free), 0)

    def _invalidate_allocations(self, explanation):
        if self.active_approved_quantity:
            previous = self.active_approved_quantity
            self._set({'active_approved_quantity': 0})
            self._event('administrative_allocation_invalidated', explanation, previous, 0)
        current = self.proposal_ids.filtered(lambda p: p.decision == 'approved' and p.validity in ('current', 'legacy'))
        current.sudo().write({'validity': 'superseded', 'superseded_at': fields.Datetime.now()})

    def action_revise_reported_scope(self, quantity=None, explanation=None, expected_revision=None):
        """Correct a manual report without changing its original facts or stock."""
        self._authorize(investigator=True)
        if quantity is None:
            return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.scope.wizard', 'view_mode': 'form',
                    'target': 'new', 'context': {'default_case_id': self.id, 'default_quantity': self.manual_scope_quantity,
                                               'default_case_revision': self.case_revision}}
        with self.env.cr.savepoint():
            self._lock_workflow()
            if self.detection_source != 'manual' or self.status not in ('open', 'investigating', 'rejected', 'reopened'):
                raise UserError('Only an editable manual report can have its reported scope corrected.')
            if expected_revision is not None and expected_revision != self.case_revision:
                raise UserError('This report changed. Open a new correction dialog.')
            if not math.isfinite(quantity) or quantity < 0 or len((explanation or '').strip()) < 10:
                raise ValidationError('A finite nonnegative scope and meaningful correction explanation are required.')
            if quantity and self.scope_kind == 'review':
                raise ValidationError('A nonquantity review cannot allocate units.')
            if quantity and not self.line_id:
                raise ValidationError('A quantity report requires an affected product line.')
            if self.discrepancy_type == 'damage' and quantity > max(self.line_id.gross_dispatched, self.line_id.gross_received):
                raise ValidationError('Damage exceeds the observed source quantity.')
            old = self.manual_scope_quantity
            if old == quantity:
                return True
            current = min(quantity, self._pool_capacity()) if self.scope_kind == 'source' else quantity
            self._invalidate_allocations('The manually reported scope was corrected: ' + explanation)
            self._set({'quantity': current, 'manual_scope_quantity': quantity, 'case_revision': self.case_revision + 1,
                       'source_review_required': bool(self.approved_quantity)})
            self._event('reported_scope_revised', explanation, old, quantity)
            if self.discrepancy_type == 'damage':
                reports = self.search([('reconciliation_id', '=', self.reconciliation_id.id),
                    ('line_id', '=', self.line_id.id), ('discrepancy_type', '=', 'damage')])
                overlaps = reports.filtered(lambda c: c.quantity > 0)
                reports._set({'damage_overlap': False})
                if len(overlaps) > 1:
                    overlaps._set({'damage_overlap': True})
        return True

    def _authorize(self, manager=False, investigator=False):
        self.ensure_one()
        self.check_access('read')
        if self.env.su:
            return
        if not self.env.user.has_group(GROUP + ('manager' if manager else 'user')) or self.company_id not in self.env.companies:
            raise AccessError('Authorized reconciliation role and company are required.')
        if investigator and not self.env.user.has_group(GROUP + 'manager') and (
                self.responsible_id != self.env.user and not (not self.responsible_id and self.create_uid == self.env.user)):
            raise AccessError('Only the assigned investigator or a reconciliation manager may change this case.')

    def _lock_workflow(self):
        self._authorize()
        engine = self.env['gt.transit.engine']
        engine._serialize_company(self.company_id)
        sources = self.reconciliation_id.source_move_ids | self._proof_moves()
        sources.check_access('read')
        engine._lock_sources(sources)
        sources.invalidate_recordset()
        sources.move_line_ids.invalidate_recordset()
        if self.reason_id:
            self.reason_id.check_access('read')
            self.env.cr.execute('SELECT id FROM gt_transit_reason WHERE id=%s FOR UPDATE', [self.reason_id.id])
            self.reason_id.invalidate_recordset()
        self.env.cr.execute('SELECT id FROM gt_transit_reconciliation WHERE id=%s FOR UPDATE', [self.reconciliation_id.id])
        self.env.cr.execute('SELECT id FROM gt_transit_discrepancy WHERE id=%s FOR UPDATE', [self.id])
        self.invalidate_recordset()
        self.reconciliation_id.invalidate_recordset()

    def _set(self, vals):
        """Private write, never authorized through caller context."""
        return super(Case, self.with_context(tracking_disable=True)).write(vals)

    def _event(self, event, explanation='', previous=None, current=None):
        self._authorize()
        return self.env['gt.transit.audit'].sudo().with_context({}).create({
            'reconciliation_id': self.reconciliation_id.id, 'discrepancy_id': self.id,
            'actor_id': self.env.uid, 'occurred_at': fields.Datetime.now(), 'event_type': event,
            'source_revision': self.reconciliation_id.source_revision,
            'previous_value': json.dumps(previous, default=str) if previous is not None else False,
            'new_value': json.dumps(current, default=str) if current is not None else False,
            'description': explanation})

    def _check_owner(self, owner):
        owner.check_access('read')
        if owner and (not owner.active or self.company_id not in owner.company_ids or not owner.has_group(GROUP + 'user') or
            not self.with_user(owner).with_context(allowed_company_ids=[self.company_id.id]).has_access('read')):
            raise ValidationError('Investigator requires active reconciliation and company access.')

    @api.model_create_multi
    def create(self, vals_list):
        allowed = {'reconciliation_id', 'line_id', 'discrepancy_type', 'reason_id', 'responsible_id', 'quantity',
                   'uom_id', 'description', 'damage_location', 'discovery_date', 'investigation_due', 'scope_kind'}
        # Strip context defaults, including material system fields and M2M commands.
        clean = self.with_context({k: v for k, v in self.env.context.items() if not k.startswith('default_')},
                                  mail_create_nosubscribe=True, mail_create_nolog=True)
        records = self.browse()
        for incoming in vals_list:
            if set(incoming) - allowed:
                raise AccessError('Case identity and review metadata are system managed.')
            vals = dict(incoming)
            kind = vals.get('discrepancy_type', 'other')
            scope = vals.get('scope_kind') or self._default_scope(kind, vals.get('quantity', 0))
            if kind != 'other' and scope != self._default_scope(kind, vals.get('quantity', 0)):
                raise ValidationError('This discrepancy type has a fixed investigation scope.')
            if vals.get('quantity') and scope != 'review' and not vals.get('line_id'):
                raise ValidationError('Quantity investigations require an affected product line.')
            vals.update(scope_kind=scope, scope_initialized=True, manual_scope_quantity=vals.get('quantity', 0),
                allocation_pool='stock' if scope == 'source' else 'condition:' + kind if scope == 'condition' else 'review')
            journey = self.env['gt.transit.reconciliation'].browse(vals.get('reconciliation_id')).exists()
            journey.ensure_one()
            journey.check_access('read')
            if not self.env.su and (not self.env.user.has_group(GROUP + 'user') or journey.company_id not in self.env.companies):
                raise AccessError('Authorized company and reconciliation access required.')
            if vals.get('line_id'):
                line = self.env['gt.transit.reconciliation.line'].browse(vals['line_id']).exists()
                line.ensure_one()
                line.check_access('read')
                vals.setdefault('uom_id', line.uom_id.id)
            # Manual creation serializes with automatic detection and damage reporting.
            self.env['gt.transit.engine']._serialize_company(journey.company_id)
            if vals.get('responsible_id') and vals['responsible_id'] != self.env.uid and not self.env.user.has_group(GROUP + 'manager'):
                raise AccessError('Only managers assign other investigators.')
            seq = self.env['ir.sequence'].sudo().search([('code', '=', 'gt.transit.case.company'), ('company_id', '=', journey.company_id.id)], limit=1)
            if not seq:
                seq = self.env['ir.sequence'].sudo().with_context({}).create({'name': 'Transit cases', 'code': 'gt.transit.case.company',
                    'company_id': journey.company_id.id, 'prefix': str(journey.company_id.id) + '/CASE/', 'padding': 5})
            vals.update(name=seq._next(), status='open', reported_at=fields.Datetime.now(),
                original_quantity=vals.get('quantity', 0), source_revision_original=journey.source_revision,
                source_revision_current=journey.source_revision)
            vals['severity'] = 'high' if vals.get('discrepancy_type') in ('damage', 'shortage', 'excess_receipt', 'missing_lot',
                'unexpected_lot', 'missing_serial', 'unexpected_serial') else 'normal'
            record = super(Case, clean).create(vals)
            record._check_owner(record.responsible_id)
            facts = record._case_material_facts()
            record._set({'current_facts': facts, 'original_facts': facts, 'material_digest': digest([facts, True])})
            record._event('case_created', 'Manual discrepancy report; physical facts unchanged.')
            if record.discrepancy_type == 'damage':
                if not record.line_id or record.quantity <= 0 or not record.damage_location or not record.discovery_date or not (record.description or '').strip():
                    raise ValidationError('Damage requires an affected line, positive quantity, location, discovery date and description.')
                if record.line_id.uom_id.compare(record.quantity, max(record.line_id.gross_dispatched, record.line_id.gross_received)) > 0:
                    raise ValidationError('Damage quantity exceeds the observed source quantity.')
                overlaps = self.search([('reconciliation_id', '=', journey.id), ('line_id', '=', record.line_id.id),
                                        ('discrepancy_type', '=', 'damage'), ('id', '!=', record.id)])
                if overlaps:
                    (record | overlaps)._set({'damage_overlap': True})
            if record.responsible_id:
                record._activity('assigned', record.responsible_id)
            record._update_investigation_status()
            records |= record
        return records

    def write(self, vals):
        allowed = {'description', 'proposed_resolution', 'resolution_evidence', 'reason_id', 'root_cause',
            'investigation_notes', 'investigation_due', 'resolution_type', 'proposed_quantity', 'stock_move_ids',
            'matching_link_id', 'review_explanation', 'disposal_move_ids'}
        if set(vals) - allowed:
            raise AccessError('Use the dedicated workflow actions for assignment, identity and review changes.')
        if 'review_explanation' in vals:
            for case in self:
                case._authorize(manager=True)
        if set(vals) == {'review_explanation'}:
            for case in self:
                case._authorize(manager=True)
                case._lock_workflow()
            return super().write(vals)
        for case in self.sorted('id'):
            case._authorize(investigator=True)
            case._lock_workflow()
            if case.status in ('pending_approval', 'resolved'):
                raise UserError('Withdraw or reopen before editing submitted case facts.')
        result = super().write(vals)
        for case in self:
            case._set({'case_revision': case.case_revision + 1})
        return result

    @api.constrains('line_id', 'reconciliation_id', 'quantity', 'uom_id', 'reason_id')
    def _validate_identity(self):
        for case in self:
            if case.line_id and case.line_id.reconciliation_id != case.reconciliation_id:
                raise ValidationError('Affected line must belong to this reconciliation.')
            if not math.isfinite(case.quantity) or case.quantity < 0 or (case.quantity and not case.uom_id):
                raise ValidationError('Quantity must be finite, nonnegative, and have a reference UoM.')
            if case.line_id and case.uom_id and case.uom_id != case.line_id.uom_id:
                raise ValidationError('Use the affected product reference UoM.')
            if case.uom_id and not math.isclose(case.quantity, case.uom_id.round(case.quantity), abs_tol=1e-9, rel_tol=1e-9):
                raise ValidationError('Reported quantity must comply with the reference UoM precision.')
            if case.discrepancy_type == 'damage' and case.product_id.tracking == 'serial' and case.quantity not in (0, 1):
                raise ValidationError('A damage report for one serial identity must report exactly one unit.')
            if case.reason_id.discrepancy_type and case.reason_id.discrepancy_type != case.discrepancy_type:
                raise ValidationError('Reason is not applicable to this discrepancy type.')
            if case.reason_id.applicable_type_ids and case.discrepancy_type not in case.reason_id.applicable_type_ids.mapped('code'):
                raise ValidationError('Reason is not applicable to this discrepancy type.')

    def unlink(self):
        raise AccessError('Investigation history cannot be deleted.')

    def _transition(self, allowed, target, event, explanation=''):
        if self.status not in allowed:
            raise UserError('This action is not allowed from the current case state.')
        old = self.status
        self._set({'status': target, 'case_revision': self.case_revision + 1})
        self._event(event, explanation, old, target)
        self._update_investigation_status()

    def _update_investigation_status(self):
        self._authorize()
        journey = self.reconciliation_id
        domain = [('reconciliation_id', '=', journey.id)]
        status = 'open' if self.search_count(domain + [('status', '!=', 'resolved')], limit=1) else 'closed'
        if journey.investigation_status != status:
            journey.sudo().write({'investigation_status': status})

    def action_assign_investigator(self, user_id=None, expected_revision=None):
        self._authorize(manager=True)
        if user_id is None:
            return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.case.review.wizard', 'view_mode': 'form',
                    'target': 'new', 'context': {'default_case_id': self.id, 'default_operation': 'assign',
                        'default_case_revision': self.case_revision}}
        with self.env.cr.savepoint():
            self._lock_workflow()
            if expected_revision is not None and self.case_revision != expected_revision:
                raise UserError('The case changed after the assignment dialog opened. Review the current assignment.')
            if self.status in ('pending_approval', 'resolved'):
                raise UserError('Withdraw or reopen before reassignment.')
            owner = self.env['res.users'].browse(user_id).exists()
            owner.ensure_one()
            self._check_owner(owner)
            if owner == self.responsible_id:
                return True
            old = self.responsible_id.id
            self._set({'responsible_id': owner.id, 'case_revision': self.case_revision + 1})
            self._event('investigator_assigned', previous=old, current=owner.id)
            self._activity('assigned', owner)
        return True

    def action_register_evidence(self):
        """Create through the protected evidence model, never nested case CRUD."""
        self.ensure_one()
        self._authorize(investigator=True)
        with self.env.cr.savepoint():
            self._lock_workflow()
            if self.status in ('pending_approval', 'resolved'):
                raise UserError('Withdraw or reopen before registering private evidence.')
        return {'type': 'ir.actions.act_window', 'name': 'Register Private Evidence',
                'res_model': 'gt.transit.evidence', 'view_mode': 'form', 'target': 'new',
                'context': {'default_case_id': self.id}}

    def action_start_investigation(self):
        self._authorize(investigator=True)
        with self.env.cr.savepoint():
            self._lock_workflow()
            if not self.responsible_id:
                self._check_owner(self.env.user)
                self._set({'responsible_id': self.env.uid})
            self._transition(('open', 'rejected', 'reopened'), 'investigating', 'investigation_started')
            self._set({'investigation_started_at': fields.Datetime.now()})
        return True

    def _validate_source_current(self):
        journey = self.reconciliation_id
        moves = journey.source_move_ids
        moves.check_access('read')
        moves.invalidate_recordset()
        moves.move_line_ids.invalidate_recordset()
        if not journey.source_revision or digest(self.env['gt.transit.engine']._snapshot(moves)) != journey.workflow_source_digest:
            raise UserError('Source movements changed or have not been synchronized. A manager must refresh and renew review.')
        self.env['gt.transit.engine']._check_fresh_source(journey)

    def _snapshot(self):
        self._validate_source_current()
        reason = self.reason_id
        reason.check_access('read')
        if not reason or not reason.active or not self.responsible_id or not self.resolution_type:
            raise ValidationError('Active reason, investigator and resolution type are required.')
        self._check_owner(self.responsible_id)
        if reason.discrepancy_type and reason.discrepancy_type != self.discrepancy_type:
            raise ValidationError('Reason does not apply to this discrepancy.')
        if reason.applicable_type_ids and self.discrepancy_type not in reason.applicable_type_ids.mapped('code'):
            raise ValidationError('Reason does not apply to this discrepancy.')
        if not (self.proposed_resolution or '').strip() or (reason.explanation_required and not (self.root_cause or '').strip()):
            raise ValidationError('Explain the proposed resolution and root cause.')
        evidence = self.evidence_ids.filtered('active')
        evidence._validate_accessible()
        if (reason.evidence_required or self.resolution_type in ('confirmed_loss', 'confirmed_damage', 'other')) and not evidence:
            raise ValidationError('Accessible case evidence is required.')
        moves = self.stock_move_ids
        moves.check_access('read')
        if any(m.company_id != self.company_id or m.state != 'done' for m in moves):
            raise ValidationError('Supporting stock references must be completed same-company movements.')
        if moves - self.reconciliation_id.source_move_ids:
            raise ValidationError('Supporting stock movements must belong to the synchronized journey source chain.')
        if reason.stock_reference_required and not moves:
            raise ValidationError('This reason requires a standard stock reference.')
        quantity = self.proposed_quantity
        if not math.isfinite(quantity) or quantity < 0:
            raise ValidationError('Proposed quantity must be finite and nonnegative.')
        if self.uom_id and not math.isclose(quantity, self.uom_id.round(quantity), abs_tol=1e-9, rel_tol=1e-9):
            raise ValidationError('Proposed quantity must comply with the reference UoM precision.')
        if self.quantity and self.scope_kind != 'review':
            if self.source_review_required and quantity > max(self.remaining_quantity - self._reaffirm_quantity(0), 0):
                raise ValidationError('Previously approved affected units require a zero-new-allocation renewed review; do not allocate the same scope twice.')
            renewed_review = (quantity == 0 and self.source_review_required and self.approved_quantity > 0 and
                self.resolution_type in ('administrative_acknowledgment', 'documentation_correction', 'matching_correction',
                                         'received_later', 'returned_to_source', 'other'))
            if not self.line_id or (quantity <= 0 and not renewed_review) or self.uom_id.compare(quantity, self.remaining_quantity) > 0:
                raise ValidationError('Proposed allocation must be positive and within the unresolved affected quantity.')
            if self.product_id.tracking == 'serial' and quantity != int(quantity):
                raise ValidationError('Serial quantities must be integral.')
            # Prevent claims against the same identity through multiple manual cases.
            # Physical-difference allocations share a capacity even when two
            # reporters chose different discrepancy labels. Damage is a separate
            # condition and never consumes physical shortage/receipt capacity.
            if self.uom_id.compare(sum(self._pool_others().mapped('active_approved_quantity')) + self.active_approved_quantity + quantity,
                                   self._pool_capacity()) > 0:
                raise ValidationError('Affected units have already been administratively allocated in another case.')
        elif quantity:
            raise ValidationError('Nonquantity findings cannot allocate units.')
        links = self.reconciliation_id.move_link_ids.filtered('active')
        relevant = links.filtered(lambda l: not self.line_id or l.line_id == self.line_id)
        types = {'received_later': 'receipt', 'returned_to_source': 'dispatch_reversal'}
        if self.resolution_type in types:
            supporting = relevant.filtered(lambda l: l.contribution_type == types[self.resolution_type] and l.move_id in moves)
            if not supporting or (quantity and self.uom_id.compare(quantity, sum(supporting.mapped('normalized_quantity'))) > 0):
                raise ValidationError('This resolution requires sufficient attributable completed receipt or return evidence.')
            if self.line_id and self.line_id.outstanding > 0:
                raise ValidationError('A receipt or return cannot administratively clear units that remain physically outstanding. Continue investigating the residual scope.')
        if self.resolution_type == 'documentation_correction' and not moves:
            raise ValidationError('Documentation correction requires completed correction references.')
        if self.resolution_type == 'documentation_correction':
            current_physical = self._material_facts(self.reconciliation_id, self.line_id)
            if all((self.original_facts or {}).get(key) == current_physical[key] for key in ('lines', 'links')):
                raise ValidationError('No verified source correction has changed the originally detected facts.')
        if self.resolution_type == 'confirmed_loss' and (self.scope_kind != 'source' or not self.line_id or quantity <= 0 or self.line_id.uom_id.compare(quantity, self.line_id.outstanding) > 0):
            raise ValidationError('Confirmed loss requires an affected physical outstanding identity.')
        if self.resolution_type == 'matching_correction':
            link = self.matching_link_id
            link.check_access('read')
            if (not link or link.reconciliation_id != self.reconciliation_id or
                (self.line_id and link.line_id != self.line_id) or link.attribution_method != 'manual' or
                not link.active or not link.review_reference):
                raise ValidationError('Matching correction requires an active authorized matching review.')
        if self.resolution_type == 'confirmed_damage' and (self.discrepancy_type != 'damage' or quantity <= 0):
            raise ValidationError('Confirmed damage requires a damage report.')
        disposals = self.disposal_move_ids
        disposals.check_access('read')
        if self.damage_location == 'disposed':
            if not disposals or any(m.company_id != self.company_id or m.state != 'done' or not m.is_scrap or
                m.product_id != self.product_id or m.picking_id not in self.reconciliation_id.receipt_picking_ids or
                (self.lot_id and m.move_line_ids.lot_id != self.lot_id) for m in disposals):
                raise ValidationError('Disposed damage requires completed standard scrap references on this journey receipt and tracking identity.')
        if self.damage_overlap and self.resolution_type == 'confirmed_damage':
            raise ValidationError('Potential overlapping damage reports require source-unit attribution; confirmation is blocked.')
        if self.scope_kind == 'source' and quantity and self.resolution_type in ('documentation_correction', 'matching_correction'):
            raise ValidationError('A corrected movement or match cannot administratively consume a remaining physical difference.')
        return {'case_revision': self.case_revision, 'type': self.discrepancy_type, 'quantity': self.quantity,
            'product': self.product_id.id, 'lot': self.lot_id.id, 'uom': self.uom_id.id,
            'reason': [reason.id, reason.code, reason.name, reason.description, reason.evidence_required,
                       reason.explanation_required, reason.stock_reference_required, sorted(reason.applicable_type_ids.mapped('code'))],
            'resolution': self.resolution_type, 'explanation': self.proposed_resolution, 'root_cause': self.root_cause,
            'proposed_quantity': quantity, 'approved_before': self.approved_quantity,
            'active_approved_before': self.active_approved_quantity, 'allocation_pool': self._pool_name(),
            'scope_kind': self.scope_kind, 'scope_move_ids': self._scope_move_ids(),
            'reaffirmed_quantity': self._reaffirm_quantity(quantity),
            'source_review_required': self.source_review_required,
            'investigation_description': self.description, 'investigation_notes': self.investigation_notes,
            'evidence': [[e.id, e.revision, e.checksum] for e in evidence.sorted('id')],
            'moves': moves.sorted('id').ids, 'matching_link': self.matching_link_id.id,
            'disposals': [[m.id, str(m.date), m.quantity_product_uom, m.state] for m in disposals.sorted('id')],
            'source_revision': self.reconciliation_id.source_revision,
            'facts': self._case_material_facts(),
            'investigator': self.responsible_id.id}

    def action_submit_resolution(self):
        self._authorize(investigator=True)
        with self.env.cr.savepoint():
            self._lock_workflow()
            if self.status != 'investigating':
                raise UserError('Only an active investigation can be submitted.')
            snapshot = self._snapshot()
            proposal = self.env['gt.transit.proposal'].sudo().with_context({}).create({
                'case_id': self.id, 'revision': self.case_revision, 'snapshot': snapshot,
                'source_revision': self.reconciliation_id.source_revision, 'submitted_by': self.env.uid,
                'submitted_at': fields.Datetime.now()})
            proposal.sudo().write({'validity': 'pending'})
            self._set({'current_proposal_id': proposal.id, 'submitted_revision': self.reconciliation_id.source_revision})
            self._set({'current_facts': snapshot['facts'], 'material_digest': digest([snapshot['facts'], self.finding_present])})
            self._transition(('investigating',), 'pending_approval', 'resolution_submitted', str(proposal.id))
            # The submitted revision is the material revision before the state-only transition.
            self._set({'case_revision': proposal.revision})
            managers = self.env.ref(GROUP + 'manager').all_user_ids.filtered(lambda u:
                u.active and u != self.env.user and self.company_id in u.company_ids)
            for manager in managers:
                if self.with_user(manager).with_context(allowed_company_ids=[self.company_id.id]).has_access('read'):
                    self._activity('review', manager, replace=False)
        return True

    def action_withdraw_resolution(self):
        self._authorize(investigator=True)
        with self.env.cr.savepoint():
            self._lock_workflow()
            self._transition(('pending_approval',), 'investigating', 'submission_withdrawn')
            self.current_proposal_id.sudo().write({'decision': 'withdrawn', 'validity': 'superseded'})
            self._close_activities()
        return True

    def _review(self, approve, notes, proposal_id=None, revision=None):
        self._authorize(manager=True)
        with self.env.cr.savepoint():
            self._lock_workflow()
            proposal = self.current_proposal_id
            if self.status != 'pending_approval' or not proposal or proposal.decision != 'pending':
                raise UserError('A current pending proposal is required.')
            if proposal_id is not None and (proposal.id != proposal_id or self.case_revision != revision):
                raise UserError('The displayed proposal has changed. Open the current submission and review it again.')
            if proposal.submitted_by == self.env.user:
                raise AccessError('A different authorized manager must review this proposal.')
            if not approve and len((notes or '').strip()) < 10:
                raise ValidationError('A meaningful rejection reason is required.')
            if proposal.revision != self.case_revision or proposal.snapshot != self._snapshot():
                raise UserError('The proposal, reason, evidence or source facts changed; withdraw and renew the review.')
            quantity = proposal.snapshot['proposed_quantity'] if approve else 0
            reaffirmed = proposal.snapshot.get('reaffirmed_quantity', 0) if approve else 0
            proposal.sudo().write({'decision': 'approved' if approve else 'rejected', 'reviewed_by': self.env.uid,
                'reviewed_at': fields.Datetime.now(), 'review_notes': notes, 'approved_quantity': quantity,
                'reaffirmed_quantity': reaffirmed, 'validity': 'current' if approve else 'superseded'})
            self._set({'reviewer_id': self.env.uid, 'reviewed_at': fields.Datetime.now(), 'review_notes': notes or '',
                'approved_quantity': self.approved_quantity + quantity,
                'active_approved_quantity': self.active_approved_quantity + quantity + reaffirmed,
                'allocation_pool': self._pool_name(),
                'source_review_required': False if approve else self.source_review_required,
                'late_receipt_review': False if approve else self.late_receipt_review})
            partial = approve and self.quantity and self.uom_id.compare(self.remaining_quantity, 0) > 0
            self._transition(('pending_approval',), 'resolved' if approve else 'rejected', 'resolution_approved' if approve else 'resolution_rejected', notes)
            if partial:
                self._transition(('resolved',), 'reopened', 'partial_resolution', 'Approved portion retained; residual scope remains open.')
            self._close_activities()
            if self.responsible_id:
                self._activity('approved' if approve else 'rejected', self.responsible_id)
        return True

    def action_approve_resolution(self, proposal_id=None, revision=None):
        self._authorize(manager=True)
        if proposal_id is not None:
            return self._review(True, self.review_explanation or '', proposal_id, revision)
        if self.status != 'pending_approval':
            raise UserError('A current pending proposal is required.')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.case.review.wizard', 'view_mode': 'form',
                'target': 'new', 'context': {'default_case_id': self.id, 'default_operation': 'approve',
                    'default_proposal_id': self.current_proposal_id.id, 'default_case_revision': self.case_revision}}

    def action_reject_resolution(self):
        self._authorize(manager=True)
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.case.review.wizard', 'view_mode': 'form',
                'target': 'new', 'context': {'default_case_id': self.id, 'default_operation': 'reject',
                    'default_proposal_id': self.current_proposal_id.id, 'default_case_revision': self.case_revision}}

    def action_reopen_case(self):
        self._authorize(manager=True)
        with self.env.cr.savepoint():
            self._lock_workflow()
            if not (self.review_explanation or '').strip():
                raise ValidationError('Provide a reason for reopening.')
            self._transition(('resolved',), 'reopened', 'case_reopened', self.review_explanation)
            self._invalidate_allocations('Manager requested renewed review: ' + self.review_explanation)
            self._set({'source_review_required': bool(self.approved_quantity)})
            if self.responsible_id:
                self._activity('reopened', self.responsible_id)
        return True

    def action_override_severity(self, severity=None, reason=None):
        self._authorize(manager=True)
        if severity is None:
            return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.case.review.wizard', 'view_mode': 'form',
                    'target': 'new', 'context': {'default_case_id': self.id, 'default_operation': 'severity',
                        'default_severity': self.severity}}
        with self.env.cr.savepoint():
            self._lock_workflow()
            if severity not in ('low', 'normal', 'high', 'critical') or not (reason or '').strip():
                raise ValidationError('Valid severity and explanation are required.')
            if severity != self.severity:
                old = self.severity
                self._set({'severity': severity})
                self._event('severity_override', reason, old, severity)
        return True

    def _close_activities(self):
        self.activity_ids.filtered(lambda a: a.summary and a.summary.startswith('Transit:')).with_context(
            mail_activity_quick_update=True, mail_notify_force_send=False).action_feedback(
                feedback='Completed or superseded by a recorded transit workflow event.')

    def _activity(self, event, recipient, replace=True):
        try:
            self._check_owner(recipient)
        except (AccessError, ValidationError):
            # Access revocation must not roll back newly synchronized physical
            # facts. No activity or notification is sent to this recipient.
            self._event('activity_recipient_unavailable', 'Assign a currently authorized investigator before continuing review.')
            return False
        summary = 'Transit: ' + event.replace('_', ' ').title()
        if replace:
            self._close_activities()
        if not self.activity_ids.filtered(lambda a: a.user_id == recipient and a.summary == summary):
            # Suppress activity emails; authorized in-app activities and bus remain.
            self.with_context(mail_activity_quick_update=True, mail_create_nosubscribe=True,
                mail_activity_automation_skip=False).activity_schedule('mail.mail_activity_data_todo',
                date_deadline=self.investigation_due or fields.Date.today(), summary=summary, user_id=recipient.id)

    @api.model
    def _material_facts(self, journey, line=None):
        lines = line or journey.line_ids
        relevant = journey.move_link_ids.filtered(lambda l: l.active and (not line or l.line_id == line))
        return {'lines': [[l.id, l.product_id.id, l.lot_id.id, l.owner_id.id, l.gross_dispatched, l.gross_received,
                          l.dispatch_reversals, l.receipt_reversals, l.outstanding, l.excess, l.ambiguous] for l in lines.sorted('id')],
                'links': [[l.id, l.move_id.id, l.move_line_id.id, l.normalized_quantity, l.contribution_type,
                           str(l.movement_at), l.active, l.review_reference] for l in relevant.sorted('id')]}

    def _proof_moves(self):
        references = self.stock_move_ids | self.disposal_move_ids
        historical = self.proposal_ids.filtered(lambda p: p.decision == 'approved')
        for proposal in historical:
            references |= self.env['stock.move'].browse(proposal.snapshot.get('moves', []) +
                [row[0] for row in proposal.snapshot.get('disposals', [])])
        return references

    def _case_material_facts(self):
        self.ensure_one()
        facts = self._material_facts(self.reconciliation_id, self.line_id)
        references = self._proof_moves()
        references.check_access('read')
        # Compare evidence-bearing facts, excluding downstream graph edges and
        # display metadata that do not invalidate a completed receipt/correction.
        facts['supporting_stock'] = [[m.id, m.company_id.id, m.state, m.product_id.id,
            m.quantity, m.uom_id.id, m.uom_id.factor, m.product_id.uom_id.id,
            m.location_id.id, m.location_dest_id.id, str(m.date), m.is_scrap,
            m.origin_returned_move_id.id, m.picking_id.id,
            [[ml.id, ml.quantity, ml.uom_id.id, ml.uom_id.factor, ml.lot_id.id, ml.owner_id.id,
              ml.location_id.id, ml.location_dest_id.id] for ml in m.move_line_ids.sorted('id')]]
            for m in references.sorted('id')]
        return facts

    @api.model
    def _consume_findings(self, journey):
        """After engine persistence, under its locks. Never calls synchronization."""
        self.env['gt.transit.engine']._authorize(journey.company_id, journey)
        source_digest = digest(self.env['gt.transit.engine']._snapshot(journey.source_move_ids))
        if journey.workflow_source_digest != source_digest:
            journey.sudo().write({'workflow_source_digest': source_digest})
        cases = self.search([('reconciliation_id', '=', journey.id)])
        qualifying = journey.finding_ids.filtered(lambda f: f.active and f.severity in ('difference', 'uncertain'))
        detected = {}
        for finding in qualifying:
            if finding.code == 'cancelled_receipt_shortage':
                for line in journey.line_ids.filtered(lambda l: l.outstanding > 0):
                    detected[finding.key + ':' + str((line.product_id.id, line.lot_id.id, line.owner_id.id))] = finding
            else:
                detected[finding.key] = finding
        if journey.deadline_status in ('overdue', 'possibly_overdue'):
            detected['overdue:journey'] = None
        policy = journey._select_policy()
        automatic = len(policy) == 1 and policy.auto_create_cases
        owner = policy.responsible_id if len(policy) == 1 else self.env['res.users']
        configuration = self.env['gt.transit.automation.config'].search([('company_id', '=', journey.company_id.id)], limit=1)
        if not owner and configuration:
            owner = configuration.investigator_id
        if owner and (not owner.active or journey.company_id not in owner.company_ids or not owner.has_group(GROUP + 'user')):
            owner = self.env['res.users']
        for key, finding in detected.items():
            existing = cases.filtered(lambda c: c.finding_key == key)
            if key == 'overdue:journey' and configuration and not configuration.overdue_enabled and not existing:
                continue
            if existing or not automatic:
                continue
            code = finding.code if finding else 'overdue_transit'
            kind = {'cancelled_receipt_shortage': 'shortage', 'missing_linkage': 'missing_movement_linkage',
                    'ambiguous_receipt': 'ambiguous_movement_attribution', 'duplicate_serial': 'inconsistent_source_quantity',
                    'missing_tracking': 'inconsistent_source_quantity'}.get(code, code)
            valid_types = dict(self._fields['discrepancy_type'].selection)
            if kind not in valid_types:
                kind = 'ambiguous_movement_attribution' if finding and finding.severity == 'uncertain' else 'other'
            line = journey.line_ids.filtered(lambda l: str((l.product_id.id, l.lot_id.id, l.owner_id.id)) in key)
            if len(line) != 1:
                line = self.env['gt.transit.reconciliation.line']
            quantity = (line.excess if kind.startswith(('excess', 'unexpected')) else line.outstanding) if line else 0
            case = self.create({'reconciliation_id': journey.id, 'discrepancy_type': kind,
                'line_id': line.id, 'quantity': quantity, 'uom_id': line.uom_id.id,
                'responsible_id': owner.id,
                'description': finding.detail if finding else 'Transit deadline requires investigation; possible delay remains uncertain.'})
            case._set({'detection_source': 'engine', 'finding_key': key, 'finding_id': finding.id if finding else False,
                'severity': 'critical' if kind in ('inconsistent_source_quantity', 'invalid_reversal', 'ambiguous_movement_attribution') else
                            'normal' if kind == 'overdue_transit' else 'high'})
            case._event('finding_associated', key)
            cases |= case
        for case in cases:
            facts = case._case_material_facts()
            present = case.finding_key in detected if case.detection_source == 'engine' else True
            material = digest([facts, present])
            if material == case.material_digest:
                continue
            previous = case.current_facts
            previous_normalized = dict(previous or {})
            previous_normalized.setdefault('supporting_stock', [])
            changed = bool(case.material_digest) and digest([previous_normalized, case.finding_present]) != material
            vals = {'material_digest': material, 'current_facts': facts, 'finding_present': present,
                    'source_revision_current': journey.source_revision}
            if case.line_id and case.scope_kind == 'source':
                current_quantity = case.line_id.excess if case.discrepancy_type.startswith(('excess', 'unexpected')) else case.line_id.outstanding
                vals['quantity'] = current_quantity if case.detection_source == 'engine' else min(case.manual_scope_quantity, current_quantity)
            case._set(vals)
            if changed:
                case._set({'case_revision': case.case_revision + 1})
                if case.approved_quantity:
                    case._invalidate_allocations('Material source facts changed; historical approvals retained.')
                    case._set({'source_review_required': True})
                case._event('source_facts_changed', 'Relevant source facts changed; previous decisions retained.', previous, facts)
                if case.status == 'pending_approval':
                    case.current_proposal_id.sudo().write({'decision': 'invalidated', 'validity': 'superseded'})
                    case._transition(('pending_approval',), 'investigating', 'approval_invalidated')
                    case._close_activities()
                elif case.status == 'resolved' and not (case.detection_source == 'manual' and not case.manual_scope_quantity):
                    case._transition(('resolved',), 'reopened', 'case_reopened', 'Material stock facts changed after approval.')
                    old_received = {row[0]: row[5] for row in (previous or {}).get('lines', [])}
                    if any(row[5] > old_received.get(row[0], 0) for row in facts['lines']):
                        case._set({'late_receipt_review': True})
                        case._event('late_receipt_detected', 'Completed receipt references retained in current facts.', previous, facts)
                    if case.responsible_id:
                        case._activity('reopened', case.responsible_id)
        # Independent administrative state; never writes physical status or quantities.
        status = 'open' if cases.filtered(lambda c: c.status != 'resolved') else 'closed' if cases else 'none'
        if journey.investigation_status != status:
            journey.sudo().write({'investigation_status': status})


class ReviewWizard(models.TransientModel):
    _name = 'gt.transit.case.review.wizard'
    _description = 'Case assignment or reasoned rejection'
    case_id = fields.Many2one('gt.transit.discrepancy', required=True)
    operation = fields.Selection([('assign', 'Assign'), ('approve', 'Approve'), ('reject', 'Reject'), ('severity', 'Change severity')], required=True)
    responsible_id = fields.Many2one('res.users')
    explanation = fields.Text()
    proposal_id = fields.Many2one('gt.transit.proposal', readonly=True)
    case_revision = fields.Integer(readonly=True)
    proposal_snapshot = fields.Json(related='proposal_id.snapshot', readonly=True, compute_sudo=False)
    severity = fields.Selection([(x, x.title()) for x in ['low', 'normal', 'high', 'critical']])

    @api.constrains('case_id', 'proposal_id')
    def _validate_target(self):
        for wizard in self:
            wizard.case_id._authorize(manager=True)
            if wizard.proposal_id:
                wizard.proposal_id.check_access('read')
                if wizard.proposal_id.case_id != wizard.case_id:
                    raise ValidationError('Proposal must belong to this authorized case.')

    def action_apply(self):
        self.ensure_one()
        if self.operation == 'assign':
            self.case_id.action_assign_investigator(self.responsible_id.id, expected_revision=self.case_revision)
        elif self.operation == 'severity':
            self.case_id.action_override_severity(self.severity, self.explanation)
        else:
            if not self.proposal_id or self.proposal_id.case_id != self.case_id:
                raise UserError('Open the current submission before reviewing it.')
            self.case_id._review(self.operation == 'approve', self.explanation, self.proposal_id.id, self.case_revision)
        return {'type': 'ir.actions.act_window_close'}


class ScopeWizard(models.TransientModel):
    _name = 'gt.transit.scope.wizard'
    _description = 'Correct a manually reported investigation scope'
    case_id = fields.Many2one('gt.transit.discrepancy', required=True)
    quantity = fields.Float(aggregator=False, required=True)
    explanation = fields.Text(required=True)
    case_revision = fields.Integer(required=True)

    @api.constrains('case_id')
    def _validate_target(self):
        for wizard in self:
            wizard.case_id._authorize(investigator=True)

    def action_apply(self):
        self.ensure_one()
        self.case_id.action_revise_reported_scope(self.quantity, self.explanation, self.case_revision)
        return {'type': 'ir.actions.act_window_close'}
