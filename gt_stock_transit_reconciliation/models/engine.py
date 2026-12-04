"""Read-only stock reconciliation. All mutations target this addon's tables."""
import hashlib
import json
import math
from collections import defaultdict

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class AllocationGuard(models.Model):
    _name = 'gt.transit.guard'
    _description = 'Transactional company allocation mutex'
    company_id = fields.Many2one('res.company', required=True)
    generation = fields.Integer(default=0)
    _company_unique = models.Constraint('UNIQUE(company_id)', 'One allocation guard per company.')


class Finding(models.Model):
    _name = 'gt.transit.finding'
    _description = 'Reconciliation engine finding'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', required=True, check_company=True, index=True)
    company_id = fields.Many2one(related='reconciliation_id.company_id', store=True, index=True)
    key = fields.Char(required=True, index=True)
    code = fields.Char(required=True, index=True)
    category = fields.Selection([('pending', 'Pending transit'), ('physical', 'Physical difference'),
                                 ('uncertain', 'Attribution requires review')], required=True)
    description = fields.Text(required=True)
    current = fields.Boolean(default=True, index=True)
    source_revision = fields.Char(required=True)
    move_id = fields.Many2one('stock.move', check_company=True, index=True)
    line_id = fields.Many2one('gt.transit.reconciliation.line', check_company=True)
    _key_unique = models.Constraint('UNIQUE(reconciliation_id, key, source_revision)', 'Duplicate finding.')


class ManualAllocation(models.Model):
    _name = 'gt.transit.manual.allocation'
    _description = 'Reviewed movement attribution history'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', required=True, check_company=True, index=True)
    company_id = fields.Many2one(related='reconciliation_id.company_id', store=True, index=True)
    move_line_id = fields.Many2one('stock.move.line', required=True, check_company=True, index=True)
    quantity = fields.Float(required=True)
    contribution_type = fields.Selection([(x, x) for x in ['dispatch', 'receipt', 'dispatch_reversal', 'receipt_reversal']], required=True)
    manager_id = fields.Many2one('res.users', required=True)
    confirmed_at = fields.Datetime(required=True)
    justification = fields.Text(required=True)
    source_revision = fields.Char(required=True)
    current = fields.Boolean(default=True, index=True)
    revoked_by_id = fields.Many2one('res.users')
    revoked_at = fields.Datetime()
    revocation_reason = fields.Text()


class Engine(models.AbstractModel):
    _name = 'gt.transit.engine'
    _description = 'Stock transit reconciliation service'
    GRAPH_LIMIT = 2000

    @api.model
    def _authorize(self, records):
        if not self.env.user.has_group('gt_stock_transit_reconciliation.group_manager'):
            raise AccessError('Transit manager access required.')
        records.check_access('read')
        if any(c not in self.env.companies for c in records.company_id):
            raise AccessError('Company is outside the active scope.')

    @api.model
    def _lock(self, company):
        """A row UPDATE forces RR snapshot conflicts to retry the entire RPC.

        A SELECT/advisory lock alone cannot refresh a PostgreSQL RR snapshot.
        The guard intentionally serializes allocation writers within a company.
        """
        if company not in self.env.companies:
            raise AccessError('Company is outside the active scope.')
        self.env.cr.execute('''INSERT INTO gt_transit_guard (company_id, generation)
            VALUES (%s, 1) ON CONFLICT (company_id) DO UPDATE
            SET generation = gt_transit_guard.generation + 1 RETURNING id''', [company.id])
        self.env.invalidate_all()

    def _warehouse(self, location, company):
        if location.usage != 'internal' or location.company_id != company:
            return self.env['stock.warehouse']
        ancestors = [int(i) for i in (location.parent_path or '').split('/') if i]
        warehouses = self.env['stock.warehouse'].search([
            ('company_id', '=', company.id), ('view_location_id', 'in', ancestors)])
        return warehouses if len(warehouses) == 1 else self.env['stock.warehouse']

    def _boundary(self, move):
        if move.is_inventory or move.is_scrap:
            return None
        src, dst, company = move.location_id, move.location_dest_id, move.company_id
        if src.usage == 'internal' and dst.usage == 'transit':
            wh, transit, kind = self._warehouse(src, company), dst, 'dispatch'
        elif src.usage == 'transit' and dst.usage == 'internal':
            wh, transit, kind = self._warehouse(dst, company), src, 'receipt'
        else:
            return None
        if transit.company_id and transit.company_id != company:
            return None
        return kind, wh, transit

    def _graph(self, seeds, company):
        """Only explicit edges, picking membership and backorder lineage qualify.

        Picking membership groups products on one shipment; it never matches an
        independent receipt sharing names, locations, dates or quantities.
        """
        seen = self.env['stock.move']
        frontier = seeds
        while frontier:
            frontier = (frontier - seen).filtered(lambda m: m.company_id == company)
            frontier.check_access('read')
            if not frontier:
                break
            seen |= frontier
            if len(seen) > self.GRAPH_LIMIT:
                raise ValidationError('Movement chain exceeds 2000 moves. Review a smaller source chain.')
            pickings = frontier.picking_id
            adjacent = frontier.move_orig_ids | frontier.move_dest_ids | frontier.origin_returned_move_id | frontier.returned_move_ids
            adjacent |= (pickings | pickings.backorder_id | pickings.backorder_ids).move_ids
            frontier = adjacent - seen
        return seen.sorted('id')

    def _snapshot(self, graph, allocations):
        return {
            'moves': [(m.id, m.company_id.id, m.state, m.product_id.id, m.product_id.tracking,
                       m.product_id.uom_id.id, m.product_uom_qty, m.quantity, m.uom_id.id,
                       m.location_id.id, m.location_dest_id.id, m.location_id.parent_path,
                       m.location_dest_id.parent_path, m.is_scrap, m.is_inventory,
                       sorted(m.move_orig_ids.ids), sorted(m.move_dest_ids.ids),
                       m.origin_returned_move_id.id, sorted(m.returned_move_ids.ids),
                       m.picking_id.id, m.picking_id.backorder_id.id, m.picking_id.state,
                       m.date, m.picking_id.date_done,
                       [(l.id, l.quantity, l.uom_id.id, l.uom_id.factor, l.lot_id.id,
                         l.owner_id.id, l.location_id.id, l.location_dest_id.id, l.date)
                        for l in m.move_line_ids.sorted('id')]) for m in graph],
            'allocations': [(a.id, a.current, a.move_line_id.id, a.quantity,
                             a.contribution_type) for a in allocations.sorted('id')],
            'warehouses': [(w.id, w.view_location_id.id) for w in self.env['stock.warehouse'].search(
                [('company_id', 'in', graph.company_id.ids)], order='id')],
            'precision': self.env['decimal.precision'].precision_get('Product Unit'),
        }

    def _compatible(self, source, target):
        # Odoo 20 conversion accepts arbitrary roots. Require a shared UoM tree.
        def root(uom):
            seen = set()
            while uom.relative_uom_id and uom.id not in seen:
                seen.add(uom.id)
                uom = uom.relative_uom_id
            return uom.id
        return root(source) == root(target)

    def _kind_for(self, move, journey):
        boundary = self._boundary(move)
        if not boundary:
            return None
        kind, wh, transit = boundary
        if not wh or transit != journey.transit_location_id:
            return None
        original = move.origin_returned_move_id
        if original:
            old = self._boundary(original)
            if not old or original.company_id != journey.company_id or original.product_id != move.product_id:
                return None
            if old[0] == 'dispatch' and kind == 'receipt' and wh == journey.source_warehouse_id and old[1] == wh and old[2] == transit:
                return 'dispatch_reversal'
            if old[0] == 'receipt' and kind == 'dispatch' and wh == journey.destination_warehouse_id and old[1] == wh and old[2] == transit:
                return 'receipt_reversal'
            return None
        if kind == 'dispatch' and wh == journey.source_warehouse_id:
            return kind
        if kind == 'receipt' and wh == journey.destination_warehouse_id:
            return kind
        return None

    def _synchronize(self, seeds, journey=None):
        self._authorize(journey if journey else seeds)
        company = journey.company_id if journey else seeds.company_id
        company.ensure_one()
        with self.env.cr.savepoint():
            self._lock(company)
            allocations = self.env['gt.transit.manual.allocation'].search([
                ('reconciliation_id', '=', journey.id)]) if journey else self.env['gt.transit.manual.allocation']
            graph = self._graph(seeds | allocations.filtered('current').move_line_id.move_id, company)
            boundaries = [(m, self._boundary(m)) for m in graph]
            boundaries = [(m, b) for m, b in boundaries if b and not m.origin_returned_move_id]
            if not boundaries:
                raise ValidationError('No eligible transit boundary exists in this movement chain.')
            existing = self.env['gt.transit.reconciliation'].search([
                ('company_id', '=', company.id), ('source_move_ids', 'in', graph.ids)])
            if journey:
                existing |= journey
            if len(existing) > 1:
                for record in existing:
                    revision = digest(('merged_chain', sorted(graph.ids), sorted(existing.ids)))
                    if record.source_revision != revision:
                        self._persist_conflict(record, revision)
                return existing
            journey = existing or journey
            dispatches = [(m, b) for m, b in boundaries if b[0] == 'dispatch']
            receipts = [(m, b) for m, b in boundaries if b[0] == 'receipt']
            sources = {b[1].id for m, b in dispatches if b[1]}
            destinations = {b[1].id for m, b in receipts if b[1]}
            transits = {b[2].id for m, b in boundaries}
            if len(sources) == len(destinations) == 1 and sources == destinations:
                raise ValidationError('Same-warehouse transit staging is excluded.')
            source = next(iter(sources)) if len(sources) == 1 else False
            destination = next(iter(destinations)) if len(destinations) == 1 else False
            anchor = (dispatches or receipts)[0][0]
            if not journey:
                journey = self.env['gt.transit.reconciliation'].sudo().with_context({}).create({
                    'company_id': company.id, 'identity_key': 'move:%s' % anchor.id,
                    'source_warehouse_id': source, 'destination_warehouse_id': destination,
                    'transit_location_id': boundaries[0][1][2].id,
                    'physical_status': 'unmatched', 'investigation_status': 'none',
                    'responsible_id': False, 'source_revision': False,
                    'anchor_move_id': anchor.id, 'source_move_ids': [(6, 0, graph.ids)]})
                journey = journey.with_env(self.env)
            # Never rewrite an established route because a late edge changes it.
            route_conflict = bool((journey.source_warehouse_id and source and journey.source_warehouse_id.id != source)
                                  or (journey.destination_warehouse_id and destination and journey.destination_warehouse_id.id != destination))
            if not route_conflict:
                journey.sudo().write({'source_warehouse_id': journey.source_warehouse_id.id or source,
                                      'destination_warehouse_id': journey.destination_warehouse_id.id or destination})
            allocations = self.env['gt.transit.manual.allocation'].search([('reconciliation_id', '=', journey.id)])
            snapshot = self._snapshot(graph, allocations)
            snapshot['route'] = (journey.source_warehouse_id.id, journey.destination_warehouse_id.id,
                                 journey.transit_location_id.id)
            revision = digest(snapshot)
            if revision == journey.source_revision:
                return journey
            lines = graph.move_line_ids.sorted('id')
            if lines:
                self.env.cr.execute('SELECT id FROM stock_move_line WHERE id IN %s ORDER BY id FOR UPDATE', [tuple(lines.ids)])
            facts, findings = self._attribute(graph, journey, allocations.filtered('current'))
            if route_conflict or len(transits) != 1 or len(sources) > 1 or len(destinations) > 1 or any(not b[1] for m, b in boundaries):
                findings.append(('ambiguous_movement_attribution', 'uncertain', 'Warehouse or transit boundaries are ambiguous.', False, None))
            if not journey.source_warehouse_id or not journey.destination_warehouse_id:
                findings.append(('missing_movement_linkage', 'uncertain', 'The opposite warehouse boundary is not proven.', False, None))
            self._persist(journey, graph, facts, findings, revision)
            return journey

    def _persist_conflict(self, journey, revision):
        journey.sudo().write({'physical_status': 'unmatched', 'source_revision': revision,
                              'sync_warning': 'New relationships connect existing journeys. Attribution requires manager review.',
                              'last_sync_at': fields.Datetime.now()})
        self.env['gt.transit.finding'].sudo().create({
            'reconciliation_id': journey.id, 'key': 'merged_chain', 'code': 'ambiguous_movement_attribution',
            'category': 'uncertain', 'description': journey.sync_warning, 'current': True, 'source_revision': revision})
        self.env['gt.transit.audit']._record_event(journey, 'chain_conflict', journey.sync_warning)

    def _attribute(self, graph, journey, allocations):
        facts, findings = [], []
        Link = self.env['gt.transit.move.link']
        manual_by_line = defaultdict(list)
        for allocation in allocations:
            manual_by_line[allocation.move_line_id.id].append(allocation)
        for move in graph:
            if move.state != 'done':
                continue
            kind = self._kind_for(move, journey)
            if not kind:
                if move.origin_returned_move_id:
                    findings.append(('unsupported_return', 'uncertain', 'Return does not reverse a proven boundary.', move.id, None))
                continue
            if kind == 'receipt':
                # A connected graph alone is insufficient: prove a directional
                # upstream path to a dispatch within this journey.
                upstream, frontier = set(), move.move_orig_ids
                while frontier:
                    frontier = frontier.filtered(lambda m: m.company_id == journey.company_id and m.id not in upstream)
                    upstream.update(frontier.ids)
                    if len(upstream) > self.GRAPH_LIMIT:
                        raise ValidationError('Upstream graph exceeds the traversal limit.')
                    frontier = frontier.move_orig_ids
                proven = any(self._kind_for(m, journey) == 'dispatch' for m in graph if m.id in upstream)
            else:
                proven = True
            for ml in move.move_line_ids.sorted('id'):
                key = (ml.product_id.id, ml.lot_id.id, ml.owner_id.id)
                if not self._compatible(ml.uom_id, ml.product_id.uom_id):
                    findings.append(('invalid_uom_conversion', 'uncertain', 'Source UoM is outside the product reference tree.', move.id, key))
                    continue
                qty = ml.uom_id._compute_quantity(ml.quantity, ml.product_id.uom_id, round=False)
                if not math.isfinite(qty) or qty < 0:
                    findings.append(('inconsistent_source_quantities', 'physical', 'Invalid completed source quantity.', move.id, key))
                    continue
                if ml.product_id.uom_id.is_zero(qty):
                    continue
                # Verify actual line boundaries, not just move-level locations.
                if (ml.location_id != move.location_id and not ml.location_id._child_of(move.location_id)) or (ml.location_dest_id != move.location_dest_id and not ml.location_dest_id._child_of(move.location_dest_id)):
                    findings.append(('ambiguous_movement_attribution', 'uncertain', 'Actual move-line boundary differs from its move.', move.id, key))
                    continue
                manual = manual_by_line.get(ml.id, [])
                other = Link.search([('move_line_id', '=', ml.id), ('current', '=', True), ('reconciliation_id', '!=', journey.id)])
                remaining = qty - sum(other.mapped('normalized_quantity'))
                if manual:
                    for allocation in manual:
                        if allocation.contribution_type != kind or ml.product_id.uom_id.compare(allocation.quantity, remaining) > 0:
                            findings.append(('manual_matching_conflict', 'uncertain', 'Historical manual attribution conflicts with current source facts.', move.id, key))
                            continue
                        facts.append((ml, kind, allocation.quantity, allocation))
                        remaining -= allocation.quantity
                    if ml.product_id.uom_id.compare(remaining, 0) > 0:
                        findings.append(('unallocated_quantity', 'uncertain', 'Part of the actual contribution remains unallocated.', move.id, key))
                elif not proven or other:
                    findings.append(('missing_movement_linkage', 'uncertain', 'Receipt lacks exclusive proven dispatch lineage; quantity remains unallocated.', move.id, key))
                else:
                    facts.append((ml, kind, qty, None))
                if ml.product_id.tracking != 'none' and not ml.lot_id:
                    findings.append(('missing_lot', 'physical', 'Completed tracked stock has no lot or serial.', move.id, key))
        # Validate reversals against the actual original move and identity, never
        # against unrelated product totals or a different lot/owner.
        reverse_used = defaultdict(float)
        for ml, kind, qty, allocation in facts:
            if not kind.endswith('_reversal'):
                continue
            original = ml.move_id.origin_returned_move_id
            identity = (ml.product_id.id, ml.lot_id.id, ml.owner_id.id)
            base_kind = 'dispatch' if kind == 'dispatch_reversal' else 'receipt'
            capacity = sum(q for l, k, q, a in facts if l.move_id == original and k == base_kind
                           and (l.product_id.id, l.lot_id.id, l.owner_id.id) == identity)
            rev_key = (original.id, identity, kind)
            reverse_used[rev_key] += qty
            if ml.product_id.uom_id.compare(reverse_used[rev_key], capacity) > 0:
                findings.append(('invalid_reversal_attribution', 'physical', 'Reversal exceeds its original attributable tracking quantity.', ml.move_id.id, identity))
        return facts, findings

    def _persist(self, journey, graph, facts, findings, revision):
        # Old facts remain inspectable, with current=False. No source or
        # investigation history is deleted when late receipts arrive.
        journey.move_link_ids.filtered('current').sudo().write({'current': False})
        journey.finding_ids.filtered('current').sudo().write({'current': False})
        buckets = defaultdict(list)
        for fact in facts:
            ml = fact[0]
            buckets[(ml.product_id.id, ml.lot_id.id, ml.owner_id.id)].append(fact)
        existing = {(l.product_id.id, l.lot_id.id, l.owner_id.id): l for l in journey.line_ids}
        all_keys = set(buckets) | set(existing)
        line_by_key = {}
        for key in sorted(all_keys):
            group = buckets[key]
            product = self.env['product.product'].browse(key[0])
            totals = {k: sum(q for ml, kind, q, a in group if kind == k) for k in
                      ['dispatch', 'receipt', 'dispatch_reversal', 'receipt_reversal']}
            d = totals['dispatch'] - totals['dispatch_reversal']
            r = totals['receipt'] - totals['receipt_reversal']
            difference = product.uom_id.compare(d, r)
            invalid = product.uom_id.compare(d, 0) < 0 or product.uom_id.compare(r, 0) < 0
            uncertain = any(f[1] == 'uncertain' and (f[4] is None or f[4] == key) for f in findings)
            serial_invalid = product.tracking == 'serial' and any(
                product.uom_id.compare(totals[k], 1) > 0 for k in totals)
            if serial_invalid:
                findings.append(('duplicate_serial', 'physical', 'Serial contribution occurs more than once or has invalid quantity.', False, key))
            if invalid:
                findings.append(('inconsistent_source_quantities', 'physical', 'Negative net quantity requires review.', False, key))
            if difference > 0:
                findings.append(('outstanding_quantity', 'pending', 'Actual dispatched stock remains outstanding.', False, key))
                if product.tracking != 'none' and product.uom_id.is_zero(r):
                    findings.append(('missing_serial' if product.tracking == 'serial' else 'missing_lot', 'physical', 'Dispatched tracking identity has not been received.', False, key))
            if difference < 0:
                findings.append(('excess_receipt', 'physical', 'Received stock exceeds net dispatched stock for this identity.', False, key))
                if product.tracking != 'none' and product.uom_id.is_zero(d):
                    findings.append(('unexpected_serial' if product.tracking == 'serial' else 'unexpected_lot', 'physical', 'Received tracking identity was not dispatched.', False, key))
                if key[2] and any(k[0] == key[0] and k[2] != key[2] for k in buckets):
                    findings.append(('owner_mismatch', 'physical', 'Received ownership differs from dispatched ownership.', False, key))
            times = sorted(ml.move_id.date for ml, kind, q, a in group if kind == 'dispatch')
            vals = {'gross_dispatched': totals['dispatch'], 'gross_received': totals['receipt'],
                    'dispatch_reversals': totals['dispatch_reversal'], 'receipt_reversals': totals['receipt_reversal'],
                    'ambiguous': uncertain or invalid, 'matching_status': 'unmatched' if uncertain else ('difference' if difference or invalid or serial_invalid else 'matched'),
                    # Earliest dispatch is a conservative bound for pooled stock,
                    # never a claim about FIFO attribution of remaining units.
                    'outstanding_since': times[0] if times and difference > 0 else False}
            line = existing.get(key)
            if line:
                line.sudo().write(vals)
            else:
                line = self.env['gt.transit.reconciliation.line'].sudo().with_context({}).create(dict(
                    vals, reconciliation_id=journey.id, product_id=key[0], lot_id=key[1], owner_id=key[2],
                    uom_id=product.uom_id.id, planned_quantity=0, reported_damage=0))
            line_by_key[key] = line
            for ml, kind, qty, allocation in group:
                link_key = '%s:%s:%s:%s' % (journey.id, ml.id, allocation.id if allocation else 'auto', revision)
                previous = self.env['gt.transit.move.link'].search([('allocation_key', '=', link_key)])
                if previous:
                    previous.sudo().write({'current': True})
                    continue
                self.env['gt.transit.move.link'].sudo().with_context({}).create({
                    'reconciliation_id': journey.id, 'line_id': line.id, 'move_id': ml.move_id.id,
                    'move_line_id': ml.id, 'source_uom_id': ml.uom_id.id,
                    'original_quantity': ml.quantity, 'normalized_quantity': qty,
                    'source_location_id': ml.location_id.id, 'destination_location_id': ml.location_dest_id.id,
                    'contribution_type': kind, 'attribution_method': 'manual' if allocation else 'chain',
                    'manual_allocation_id': allocation.id if allocation else False,
                    'movement_at': ml.move_id.date, 'source_revision': revision,
                    'allocation_key': link_key, 'current': True})
        outstanding = any(l.outstanding for l in line_by_key.values())
        if outstanding and any(m.state == 'cancel' and self._kind_for(m, journey) == 'receipt' for m in graph):
            findings.append(('cancelled_receipt_backorder', 'physical', 'Receipt demand was cancelled while actual transit stock remains outstanding.', False, None))
        # Pending missing tracking becomes a material mismatch only after a
        # contradictory receipt, or terminal cancellation. Normal transit is pending.
        has_receipt = any(k == 'receipt' for ml, k, q, a in facts)
        findings = [f for f in findings if not (f[0] in ('missing_serial', 'missing_lot') and not has_receipt and f[3] is False)]
        uncertain = any(f[1] == 'uncertain' for f in findings)
        physical = any(f[1] == 'physical' for f in findings)
        has_dispatch = any(k == 'dispatch' for ml, k, q, a in facts)
        if uncertain:
            status = 'unmatched'
        elif physical:
            status = 'difference_detected'
        elif not has_dispatch:
            status = 'cancelled_before_dispatch' if all(m.state == 'cancel' for m in graph) else 'pending_dispatch'
        elif outstanding:
            status = 'partially_received' if has_receipt else 'in_transit'
        else:
            status = 'matched'
        for code, category, description, move_id, key in findings:
            stable_key = '%s:%s:%s' % (code, move_id or 0, key or '')
            model = self.env['gt.transit.finding']
            finding = model.search([('reconciliation_id', '=', journey.id), ('key', '=', stable_key), ('source_revision', '=', revision)])
            if finding:
                finding.sudo().write({'current': True})
            else:
                model.sudo().with_context({}).create({'reconciliation_id': journey.id, 'key': stable_key,
                    'code': code, 'category': category, 'description': description, 'current': True,
                    'source_revision': revision, 'move_id': move_id,
                    'line_id': line_by_key[key].id if key in line_by_key else False})
        current = journey.move_link_ids.filtered('current')
        dispatch = current.filtered(lambda l: l.contribution_type == 'dispatch')
        receipts = current.filtered(lambda l: l.contribution_type == 'receipt')
        journey.sudo().write({'source_move_ids': [(6, 0, graph.ids)], 'source_revision': revision,
            'last_sync_at': fields.Datetime.now(), 'physical_status': status,
            'sync_warning': '\n'.join(sorted({f[2] for f in findings if f[1] != 'pending'})),
            'first_dispatch_at': min(dispatch.mapped('movement_at')) if dispatch else False,
            'last_receipt_at': max(receipts.mapped('movement_at')) if receipts else False,
            'dispatch_picking_ids': [(6, 0, dispatch.picking_id.ids)],
            'receipt_picking_ids': [(6, 0, receipts.picking_id.ids)]})
        self.env['gt.transit.audit']._record_event(journey, 'synchronized', 'Source revision: %s; status: %s' % (revision, status))


class JourneyActions(models.Model):
    _inherit = 'gt.transit.reconciliation'
    anchor_move_id = fields.Many2one('stock.move', check_company=True, index=True)
    source_move_ids = fields.Many2many('stock.move', 'gt_transit_source_move_rel', check_company=True)
    finding_ids = fields.One2many('gt.transit.finding', 'reconciliation_id')

    def action_refresh(self):
        self.ensure_one()
        self.env['gt.transit.engine']._synchronize(self.source_move_ids, self)
        return {'type': 'ir.actions.client', 'tag': 'reload'}

    def action_manual_match(self):
        self.ensure_one()
        self.env['gt.transit.engine']._authorize(self)
        return {'type': 'ir.actions.act_window', 'name': 'Review Unmatched Movements',
                'res_model': 'gt.transit.match.wizard', 'view_mode': 'form', 'target': 'new',
                'context': {'default_reconciliation_id': self.id}}

    def action_dispatch_pickings(self):
        self.ensure_one()
        self.check_access('read')
        self.dispatch_picking_ids.check_access('read')
        return {'type': 'ir.actions.act_window', 'name': 'Dispatches', 'res_model': 'stock.picking',
                'view_mode': 'list,form', 'domain': [('id', 'in', self.dispatch_picking_ids.ids)]}

    def action_receipt_pickings(self):
        self.ensure_one()
        self.check_access('read')
        self.receipt_picking_ids.check_access('read')
        return {'type': 'ir.actions.act_window', 'name': 'Receipts', 'res_model': 'stock.picking',
                'view_mode': 'list,form', 'domain': [('id', 'in', self.receipt_picking_ids.ids)]}


class PickingActions(models.Model):
    _inherit = 'stock.picking'

    def action_transit_synchronize(self):
        self.ensure_one()
        journey = self.env['gt.transit.engine']._synchronize(self.move_ids)
        return {'type': 'ir.actions.act_window', 'name': 'Transit Reconciliation',
                'res_model': 'gt.transit.reconciliation', 'view_mode': 'list,form',
                'domain': [('id', 'in', journey.ids)]}
