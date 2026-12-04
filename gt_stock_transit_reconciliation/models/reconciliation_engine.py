"""Read-only stock reconciliation. All stock access stays in the caller's scope.

Private services may elevate ONLY the derived transit records, after authorization.
Company serialization rows are deliberately separate from stock source records.
"""
import hashlib
import json
import math
from datetime import timedelta
from collections import defaultdict

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from .quantities import physical_quantities


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


class EngineLock(models.Model):
    _name = 'gt.transit.engine.lock'
    _description = 'Transit transaction serialization'
    _inherit = 'gt.transit.protected'
    company_id = fields.Many2one('res.company', required=True, index=True)
    epoch = fields.Integer(default=0)
    _company_unique = models.Constraint('UNIQUE(company_id)', 'One serialization row per company.')


class Finding(models.Model):
    _name = 'gt.transit.finding'
    _description = 'Current and historical engine finding'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', required=True, check_company=True, index=True)
    company_id = fields.Many2one(related='reconciliation_id.company_id', store=True, index=True)
    key = fields.Char(required=True, index=True)
    code = fields.Char(required=True, index=True)
    severity = fields.Selection([('pending', 'In transit'), ('difference', 'Physical difference'), ('uncertain', 'Attribution requires review')], required=True)
    detail = fields.Text()
    active = fields.Boolean(default=True, index=True)
    source_revision = fields.Char()
    _key_unique = models.Constraint('UNIQUE(reconciliation_id, key)', 'Finding identity must be unique.')


class Engine(models.AbstractModel):
    _name = 'gt.transit.engine'
    _description = 'Stock transit reconciliation service'
    _graph_limit = 1000

    def _authorize_read(self, company, records):
        if not self.env.su and (not self.env.user.has_group('gt_stock_transit_reconciliation.group_user') or company not in self.env.companies):
            raise AccessError('Reconciliation and allowed-company source read access are required.')
        records.check_access('read')
        if any(record.company_id and record.company_id != company for record in records):
            raise AccessError('Cross-company source relationships are forbidden.')

    def _picking_family(self, pickings, company):
        seen = self.env['stock.picking']
        frontier = pickings
        while frontier:
            frontier -= seen
            if not frontier:
                break
            self._authorize_read(company, frontier)
            seen |= frontier
            if len(seen) > self._graph_limit:
                raise UserError('Picking family exceeds the safe 1000-document limit.')
            frontier = frontier.backorder_id | frontier.backorder_ids
        return seen.sorted('id')

    def _check_fresh_source(self, journey):
        """Read committed reality after locks, not the caller's older RR snapshot.

        A completely uncommitted graph cannot be referenced by another transaction.
        Mixed durable/pending inventory corrections must be committed and refreshed
        before review; no context flag or test-mode exemption bypasses this check.
        """
        moves = journey.source_move_ids
        company = journey.company_id
        self._authorize_read(company, moves)
        family = self._picking_family(moves.picking_id, company)
        with self.env.registry.cursor() as fresh_cr:
            fresh_cr.execute('SET TRANSACTION READ ONLY')
            fresh_cr.execute('SELECT id FROM stock_move WHERE id IN %s', [tuple(moves.ids) or (0,)])
            visible_moves = [row[0] for row in fresh_cr.fetchall()]
            fresh_cr.execute('SELECT id FROM stock_picking WHERE id IN %s', [tuple(family.ids) or (0,)])
            visible_pickings = [row[0] for row in fresh_cr.fetchall()]
            if not visible_moves and not visible_pickings:
                return
            fresh_env = api.Environment(fresh_cr, self.env.uid, dict(self.env.context,
                allowed_company_ids=[company.id], active_test=True))
            if not fresh_env.user.exists():
                raise UserError('Commit inventory/user setup and refresh before submitting a review.')
            fresh_engine = fresh_env['gt.transit.engine']
            fresh_company = fresh_env['res.company'].browse(company.id)
            fresh_family = fresh_engine._picking_family(fresh_env['stock.picking'].browse(visible_pickings), fresh_company)
            seeds = fresh_env['stock.move'].browse(visible_moves) | fresh_family.move_ids
            graph = fresh_engine._graph(seeds, fresh_company)
            if digest(fresh_engine._snapshot(graph)) != journey.workflow_source_digest:
                raise UserError('Inventory changed independently or has uncommitted corrections. Commit stock operations, refresh reconciliation and renew the review.')

    def _authorize(self, company, records=None):
        if not self.env.user.has_group('gt_stock_transit_reconciliation.group_manager') or company not in self.env.companies:
            raise AccessError('Reconciliation manager and allowed company are required.')
        if records is not None:
            records.check_access('read')
            if 'company_id' in records._fields and any(r.company_id and r.company_id != company for r in records):
                raise AccessError('Cross-company stock attribution is forbidden.')

    def _lock(self, company):
        self._authorize(company)
        self._serialize_company(company)

    def _serialize_company(self, company):
        """Private primitive; caller must authorize company and operation first."""
        # Advisory lock handles first-row creation; the UPDATE is essential under
        # Odoo REPEATABLE READ: stale waiters must serialize/retry, not consume a
        # capacity calculated from an old snapshot. HTTP retries whole requests.
        self.env.cr.execute('SELECT pg_advisory_xact_lock(%s, %s)', [53002, company.id])
        self.env.cr.execute('''INSERT INTO gt_transit_engine_lock (company_id, epoch)
            VALUES (%s, 1) ON CONFLICT (company_id)
            DO UPDATE SET epoch=gt_transit_engine_lock.epoch+1''', [company.id])

    def _warehouse(self, location, company):
        return self._warehouse_map(location, company).get(location.id, self.env['stock.warehouse'])

    def _warehouse_map(self, locations, company):
        # One ownership search per batch, including every possible ancestor.
        empty = self.env['stock.warehouse']
        paths = {loc.id: {int(x) for x in (loc.parent_path or '').split('/') if x}
            for loc in locations if loc.usage == 'internal' and loc.company_id in (company, self.env['res.company'])}
        ancestors = set().union(*paths.values()) if paths else set()
        warehouses = empty.search([('company_id', '=', company.id), ('view_location_id', 'in', sorted(ancestors))]) if ancestors else empty
        return {loc.id: warehouses.filtered(lambda w: w.view_location_id.id in paths.get(loc.id, set())) for loc in locations}

    def _warehouse_signature(self, moves, company):
        locations = moves.location_id | moves.location_dest_id | moves.move_line_ids.location_id | moves.move_line_ids.location_dest_id
        ancestors = {int(x) for loc in locations for x in (loc.parent_path or '').split('/') if x}
        warehouses = self.env['stock.warehouse'].search([('company_id', '=', company.id), ('view_location_id', 'in', sorted(ancestors))])
        return [(w.id, w.view_location_id.id) for w in warehouses.sorted('id')]

    def _boundary(self, move):
        if move.is_inventory or move.is_scrap or not move.product_id.is_storable:
            return None
        source, dest = move.location_id, move.location_dest_id
        if source.usage == 'internal' and dest.usage == 'transit':
            return 'dispatch'
        if source.usage == 'transit' and dest.usage == 'internal':
            return 'receipt'
        return None

    def _root_picking(self, picking):
        seen = set()
        while picking.backorder_id:
            if picking.id in seen or len(seen) >= self._graph_limit:
                raise ValidationError('Invalid picking backorder lineage.')
            seen.add(picking.id)
            picking = picking.backorder_id
        return picking

    def _anchor(self, dispatch):
        return 'picking:%s' % self._root_picking(dispatch.picking_id).id if dispatch.picking_id else 'move:%s' % dispatch.id

    def _upstream_anchors(self, move, graph):
        """Directed ancestry proves a receipt's source, not graph connectivity alone."""
        visited = self.env['stock.move']
        frontier = move.move_orig_ids & graph
        anchors = set()
        while frontier:
            frontier -= visited
            if not frontier:
                break
            visited |= frontier
            boundary = frontier.filtered(lambda m: self._boundary(m) == 'dispatch' and not m.origin_returned_move_id)
            anchors.update(self._anchor(m) for m in boundary)
            frontier = (frontier - boundary).move_orig_ids & graph
        return anchors

    def _graph(self, seeds, company):
        seen = self.env['stock.move']
        frontier = seeds
        while frontier:
            frontier = frontier - seen
            if not frontier:
                break
            self._authorize_read(company, frontier)
            # Record rules may hide an inconsistent foreign endpoint from an
            # ORM relation. Detect its existence without exposing its identity.
            self.env.cr.execute('''SELECT EXISTS (
                SELECT 1 FROM stock_move_move_rel rel
                JOIN stock_move m ON m.id=rel.move_dest_id
                WHERE rel.move_orig_id IN %s AND m.company_id<>%s
                UNION ALL
                SELECT 1 FROM stock_move_move_rel rel
                JOIN stock_move m ON m.id=rel.move_orig_id
                WHERE rel.move_dest_id IN %s AND m.company_id<>%s)''',
                [tuple(frontier.ids), company.id, tuple(frontier.ids), company.id])
            if self.env.cr.fetchone()[0]:
                raise AccessError('Movement chain crosses a company boundary.')
            if len(seen) + len(frontier) > self._graph_limit:
                raise UserError('Movement chain exceeds the safe 1000-move limit; review a smaller chain.')
            seen |= frontier
            adjacent = frontier.move_orig_ids | frontier.move_dest_ids | frontier.returned_move_ids | frontier.origin_returned_move_id
            pickings = frontier.picking_id
            family = pickings.backorder_id | pickings.backorder_ids
            adjacent |= family.move_ids | pickings.move_ids
            # Never silently traverse another company's graph.
            if any(m.company_id != company for m in adjacent):
                raise AccessError('Cross-company movement chain requires separate investigation.')
            frontier = adjacent - seen
        seen.check_access('read')
        seen.move_line_ids.check_access('read')
        return seen.sorted('id')

    def _lock_sources(self, moves):
        family = self._picking_family(moves.picking_id, moves.company_id) if moves else self.env['stock.picking']
        if family:
            self.env.cr.execute('SELECT id FROM stock_picking WHERE id IN %s ORDER BY id FOR UPDATE', [tuple(family.ids)])
        if moves:
            self.env.cr.execute('SELECT id FROM stock_move WHERE id IN %s ORDER BY id FOR UPDATE', [tuple(sorted(moves.ids))])
        if moves.move_line_ids:
            self.env.cr.execute('SELECT id FROM stock_move_line WHERE id IN %s ORDER BY id FOR UPDATE', [tuple(sorted(moves.move_line_ids.ids))])

    def _snapshot(self, moves):
        result = []
        for m in moves.sorted('id'):
            result.append((m.id, m.company_id.id, m.state, m.product_id.id, m.quantity, m.product_uom_qty,
                m.uom_id.id, m.uom_id.factor, m.product_id.uom_id.id, m.product_id.tracking,
                m.location_id.id, m.location_dest_id.id, m.location_id.parent_path,
                m.location_dest_id.parent_path, m.location_id.usage, m.location_dest_id.usage,
                m.location_id.company_id.id, m.location_dest_id.company_id.id, m.date, sorted(m.move_orig_ids.ids),
                sorted(m.move_dest_ids.ids), m.origin_returned_move_id.id,
                m.picking_id.id, m.picking_id.backorder_id.id, m.picking_id.state,
                [(l.id, l.quantity, l.uom_id.id, l.uom_id.factor, l.lot_id.id, l.owner_id.id,
                  l.company_id.id, l.lot_id.company_id.id, l.owner_id.company_id.id,
                  l.location_id.id, l.location_dest_id.id, l.location_id.parent_path,
                  l.location_dest_id.parent_path, l.date) for l in m.move_line_ids.sorted('id')]))
        units = moves.uom_id | moves.product_id.uom_id | moves.move_line_ids.uom_id
        seen = self.env['uom.uom']
        frontier = units
        while frontier:
            seen |= frontier
            if len(seen) > self._graph_limit * 4:
                raise ValidationError('UoM ancestry exceeds the safe traversal limit.')
            frontier = frontier.relative_uom_id - seen
        return {'schema': 2, 'moves': result, 'uoms': [
            (u.id, u.relative_uom_id.id, u.factor) for u in seen.sorted('id')]}

    def _uom_valid(self, source, reference):
        def root(unit):
            seen = set()
            while unit.relative_uom_id:
                if unit.id in seen:
                    return False
                seen.add(unit.id)
                unit = unit.relative_uom_id
            return unit.id
        # Odoo 20 conversion accepts arbitrary factors. Require proven UoM
        # lineage ourselves rather than accepting e.g. kilograms as units.
        source_root = root(source)
        return bool(source_root) and source_root == root(reference)

    def _quantity(self, ml):
        if not self._uom_valid(ml.uom_id, ml.product_id.uom_id):
            raise ValidationError('Source UoM has no compatible reference lineage.')
        qty = ml.uom_id._compute_quantity(ml.quantity, ml.product_id.uom_id, round=False)
        if not math.isfinite(qty) or qty < 0:
            raise ValidationError('Invalid completed source quantity.')
        return qty

    def _route(self, dispatch, moves):
        company = dispatch.company_id
        ownership = self._warehouse_map(dispatch.location_id | moves.location_dest_id, company)
        source = ownership[dispatch.location_id.id]
        transit = dispatch.location_dest_id
        destinations = self.env['stock.warehouse']
        for m in moves.filtered(lambda m: self._boundary(m) == 'receipt' and not m.origin_returned_move_id and m.location_id == transit):
            destinations |= ownership[m.location_dest_id.id]
        if transit.company_id not in (company, self.env['res.company']):
            raise AccessError('Transit location belongs to another company.')
        if not destinations:
            policies = self.env['gt.transit.route.policy'].search([('company_id', '=', company.id),
                ('source_warehouse_id', 'in', source.ids), ('transit_location_id', '=', transit.id)])
            destinations = policies.destination_warehouse_id
        if len(source) == len(destinations) == 1 and source == destinations:
            raise UserError('Transit staging within the same warehouse is excluded.')
        return (source if len(source) == 1 else self.env['stock.warehouse'],
                destinations if len(destinations) == 1 else self.env['stock.warehouse'], transit)

    def _sync_receipts(self, moves, journey=None):
        receipts = moves.filtered(lambda m: self._boundary(m) == 'receipt' and not m.origin_returned_move_id)
        if not receipts:
            raise UserError('No eligible transit boundary was found.')
        documents = self.env['gt.transit.reconciliation']
        for anchor in sorted({'receipt:' + self._anchor(m) for m in receipts}):
            own = receipts.filtered(lambda m: 'receipt:' + self._anchor(m) == anchor)
            record = journey or documents.search([('company_id', '=', moves.company_id.id), ('identity_key', '=', anchor)])
            if not record:
                location = own[0].location_id
                if location.company_id and location.company_id != moves.company_id:
                    raise AccessError('Transit location belongs to another company.')
                warehouses = self._warehouse(own[0].location_dest_id, moves.company_id)
                record = documents.sudo().with_context({}).create({
                    'company_id': moves.company_id.id, 'identity_key': anchor, 'anchor_move_id': own[0].id,
                    'source_warehouse_id': False,
                    'destination_warehouse_id': warehouses.id if len(warehouses) == 1 else False,
                    'transit_location_id': location.id})
                record = record.with_env(self.env)
            self._calculate(record, moves, self.env['stock.move'], [])
            documents |= record
        return documents

    def _sync_moves(self, seeds, journey=None):
        # Archived allocations/policies are history, never current evidence.
        # A caller's list-view active_test context cannot revive them.
        self = self.with_context(active_test=True)
        seeds = seeds.with_env(self.env)
        journey = journey.with_env(self.env) if journey else None
        company = journey.company_id if journey else seeds.company_id
        company.ensure_one()
        self._authorize(company, seeds)
        if journey:
            self._authorize(company, journey)
        with self.env.cr.savepoint():
            self._lock(company)
            moves = self._graph(seeds, company)
            self._lock_sources(moves)
            dispatches = moves.filtered(lambda m: self._boundary(m) == 'dispatch' and not m.origin_returned_move_id)
            graph_anchors = sorted(set(self._anchor(m) for m in dispatches))
            receipt_anchor = journey and journey.identity_key.startswith('receipt:')
            if receipt_anchor:
                established = {self._anchor(link.move_id) for link in journey.move_link_ids
                               if link.contribution_type == 'dispatch'}
                if established:
                    dispatches = dispatches.filtered(lambda move: self._anchor(move) in established)
                elif len(graph_anchors) > 1:
                    dispatches = self.env['stock.move']
            if journey and not receipt_anchor:
                dispatches = dispatches.filtered(lambda m: self._anchor(m) == journey.identity_key)
            if not dispatches:
                return self._sync_receipts(moves, journey)
            anchors = sorted(set(self._anchor(m) for m in dispatches))
            documents = self.env['gt.transit.reconciliation']
            for anchor in anchors:
                own = dispatches.filtered(lambda m: self._anchor(m) == anchor)
                document = journey or self.env['gt.transit.reconciliation'].search([('company_id', '=', company.id), ('identity_key', '=', anchor)])
                if not document:
                    # A previously orphaned receipt may acquire its first proven
                    # dispatch. Preserve that document's immutable receipt anchor.
                    orphans = self.env['gt.transit.reconciliation'].search([
                        ('company_id', '=', company.id), ('anchor_move_id', 'in', moves.ids),
                        ('identity_key', '=like', 'receipt:%')])
                    if len(orphans) == 1 and len(anchors) == 1:
                        document = orphans
                if not document:
                    source, dest, transit = self._route(own[0], moves)
                    policy = self.env['gt.transit.route.policy'].search([('company_id', '=', company.id),
                        ('source_warehouse_id', '=', source.id), ('destination_warehouse_id', '=', dest.id),
                        ('transit_location_id', '=', transit.id)], limit=1)
                    document = self.env['gt.transit.reconciliation'].sudo().with_context({}).create({
                        'identity_key': anchor, 'company_id': company.id,
                        'source_warehouse_id': source.id, 'destination_warehouse_id': dest.id,
                        'transit_location_id': transit.id, 'anchor_move_id': own[0].id,
                        'route_policy_id': policy.id, 'responsible_id': policy.responsible_id.id})
                    document = document.with_env(self.env)
                elif not document.source_warehouse_id or not document.destination_warehouse_id:
                    source, dest, transit = self._route(own[0], moves)
                    resolved = {}
                    if source and not document.source_warehouse_id:
                        resolved['source_warehouse_id'] = source.id
                    if dest and not document.destination_warehouse_id:
                        resolved['destination_warehouse_id'] = dest.id
                    if resolved:
                        document.sudo().write(resolved)
                policy = self.env['gt.transit.route.policy'].search([('company_id', '=', company.id),
                    ('source_warehouse_id', '=', document.source_warehouse_id.id),
                    ('destination_warehouse_id', '=', document.destination_warehouse_id.id),
                    ('transit_location_id', '=', document.transit_location_id.id)], limit=1)
                if document.route_policy_id != policy:
                    document.sudo().write({'route_policy_id': policy.id})
                self.env.cr.execute('SELECT id FROM gt_transit_reconciliation WHERE id=%s FOR UPDATE', [document.id])
                if document.source_move_ids - moves:
                    moves = self._graph(moves | document.source_move_ids, company)
                    self._lock_sources(moves)
                self._calculate(document, moves, own, graph_anchors)
                documents |= document
            return documents

    def _attribute(self, journey, moves, dispatches, manual, finding):
        contributions = []
        transit = journey.transit_location_id
        expected = {'dispatch': journey.source_warehouse_id, 'receipt': journey.destination_warehouse_id}
        ownership = self._warehouse_map(moves.location_id | moves.location_dest_id | moves.move_line_ids.location_id | moves.move_line_ids.location_dest_id, journey.company_id)
        accepted = {}
        receipt_roots = {}
        existing_allocations = self.env['gt.transit.move.link'].sudo().search([('move_id', 'in', moves.ids)])
        manual_capacity = defaultdict(float)
        for allocation in existing_allocations.filtered(lambda l: l.attribution_method == 'manual'):
            manual_capacity[allocation.move_line_id.id] += allocation.normalized_quantity
        own_anchors = {self._anchor(m) for m in dispatches}
        if not journey.source_warehouse_id or not journey.destination_warehouse_id:
            finding('missing_linkage', 'warehouse', 'uncertain', 'A warehouse boundary is missing or ambiguous; known completed facts remain visible.')
        for m in moves:
            kind = self._boundary(m)
            if m.origin_returned_move_id or not kind:
                continue
            location = m.location_id if kind == 'dispatch' else m.location_dest_id
            transit_end = m.location_dest_id if kind == 'dispatch' else m.location_id
            if transit_end != transit:
                if kind == 'dispatch' and m in dispatches:
                    finding('ambiguous_attribution', m.id, 'uncertain', 'The anchored shipment crosses multiple transit boundaries; additional stock remains unallocated.')
                continue
            wh = ownership[location.id]
            if len(wh) != 1:
                finding('ambiguous_ownership', m.id, 'uncertain', 'Warehouse ownership is missing or shared.')
                continue
            if wh != expected[kind]:
                if m.state == 'done' and (m in dispatches or journey.identity_key in self._upstream_anchors(m, moves)):
                    finding('boundary_conflict', m.id, 'uncertain', 'Source movement no longer agrees with the established warehouse boundaries.')
                continue
            if kind == 'dispatch' and m not in dispatches:
                continue
            if kind == 'receipt' and m.state == 'done':
                roots = self._upstream_anchors(m, moves)
                receipt_roots[m.id] = roots
                if not own_anchors and journey.identity_key.startswith('receipt:') and not roots:
                    accepted[m.id] = kind
                    continue
                if roots != own_anchors:
                    reviewed = manual.filtered(lambda l: l.move_id == m)
                    if reviewed and (not roots or own_anchors.intersection(roots)):
                        # Explicit review can resolve a pooled source only once
                        # all its quantities have documented manual attribution.
                        try:
                            fully_allocated = all(ml.product_id.uom_id.compare(
                                manual_capacity[ml.id], self._quantity(ml)) == 0 for ml in m.move_line_ids)
                        except ValidationError:
                            fully_allocated = False
                            finding('invalid_uom_or_quantity', m.id, 'uncertain', 'Reviewed source UoM or quantity has become invalid.')
                        if fully_allocated:
                            continue
                    finding('ambiguous_attribution' if roots else 'missing_linkage', m.id, 'uncertain',
                        'Receipt has no unique proven dispatch anchor; unallocated source quantity requires review.')
                    continue
            accepted[m.id] = kind
        if not any(kind == 'receipt' for kind in accepted.values()) and not manual.filtered(lambda l: l.contribution_type == 'receipt'):
            finding('missing_linkage', 'journey', 'uncertain', 'No destination boundary is linked; completed dispatch is preserved for review.')
        for m in moves.filtered(lambda m: bool(m.origin_returned_move_id)):
            original = m.origin_returned_move_id
            kind = accepted.get(original.id)
            if kind and m.product_id == original.product_id and m.location_id == original.location_dest_id and m.location_dest_id == original.location_id:
                accepted[m.id] = kind + '_reversal'
            elif m.state == 'done':
                finding('invalid_reversal', m.id, 'uncertain', 'Return does not reverse a proven original boundary.')
        for m in moves.filtered(lambda m: m.state == 'done'):
            kind = accepted.get(m.id)
            if not kind:
                continue
            total = 0
            for ml in m.move_line_ids:
                if ml.company_id != journey.company_id or ml.product_id != m.product_id or (ml.lot_id and (ml.lot_id.product_id != ml.product_id or ml.lot_id.company_id not in (journey.company_id, self.env['res.company']))):
                    finding('inconsistent_source', ml.id, 'uncertain', 'Completed move-line company, product or lot identity is inconsistent with its parent movement.')
                    continue
                if ml.owner_id.company_id and ml.owner_id.company_id != journey.company_id:
                    finding('owner_mismatch', ml.id, 'uncertain', 'Completed source owner belongs to another company.')
                    continue
                try:
                    qty = self._quantity(ml)
                except ValidationError as error:
                    finding('invalid_uom_or_quantity', ml.id, 'uncertain', str(error))
                    continue
                total += qty
                if ml.location_id != m.location_id or ml.location_dest_id != m.location_dest_id:
                    # Child internal bins are valid; exact boundary/transit must agree.
                    internal = ml.location_id if kind in ('dispatch', 'receipt_reversal') else ml.location_dest_id
                    tloc = ml.location_dest_id if kind in ('dispatch', 'receipt_reversal') else ml.location_id
                    required = journey.source_warehouse_id if kind in ('dispatch', 'dispatch_reversal') else journey.destination_warehouse_id
                    if tloc != transit or ownership[internal.id] != required:
                        finding('inconsistent_source', ml.id, 'uncertain', 'Move line crosses a different boundary from its move.')
                        continue
                if qty and not ml.product_id.uom_id.is_zero(qty):
                    if kind.endswith('_reversal'):
                        original = m.origin_returned_move_id
                        original_lines = original.move_line_ids.filtered(lambda l: l.product_id == ml.product_id and l.lot_id == ml.lot_id and l.owner_id == ml.owner_id)
                        try:
                            original_capacity = sum(self._quantity(l) for l in original_lines)
                        except ValidationError:
                            finding('invalid_reversal', ml.id, 'uncertain', 'Original reversible quantity cannot be safely normalized.')
                            continue
                        reversed_qty = sum(c[2] for c in contributions if c[1] == kind and c[0].move_id.origin_returned_move_id == original and c[0].lot_id == ml.lot_id and c[0].owner_id == ml.owner_id)
                        if ml.product_id.uom_id.compare(reversed_qty + qty, original_capacity) > 0:
                            finding('invalid_reversal', ml.id, 'difference', 'Return exceeds the proven original product, tracking and owner capacity.')
                    contributions.append((ml, kind, qty, 'chain', None))
            if m.product_id.uom_id.compare(total, m.uom_id._compute_quantity(m.quantity, m.product_id.uom_id, round=False)):
                finding('inconsistent_source', m.id, 'uncertain', 'Completed move quantity differs from move-line facts.')
        for link in manual:
            contributions = [c for c in contributions if c[0] != link.move_line_id]
            roots = receipt_roots.get(link.move_id.id, set())
            ml = link.move_line_id
            identity_changed = (ml.product_id != link.line_id.product_id or ml.lot_id != link.line_id.lot_id
                or ml.owner_id != link.line_id.owner_id or ml.uom_id != link.source_uom_id
                or ml.location_id != link.source_location_id or ml.location_dest_id != link.destination_location_id)
            conflict = (link.move_id.state != 'done' or self._boundary(link.move_id) != link.contribution_type or
                identity_changed or (link.contribution_type == 'receipt' and len(roots) == 1 and not own_anchors.intersection(roots)))
            if conflict:
                finding('manual_conflict', link.id, 'uncertain', 'Manual evidence retained; automatic source attribution differs.')
            if link.move_id.state != 'done' or identity_changed:
                continue
            try:
                capacity = self._quantity(link.move_line_id)
            except ValidationError:
                finding('manual_conflict', link.id, 'uncertain', 'Reviewed source quantity or UoM is no longer valid; historical decision is retained.')
                continue
            contributions.append((link.move_line_id, link.contribution_type, link.normalized_quantity, 'manual', link))
            if link.product_id.uom_id.compare(manual_capacity[link.move_line_id.id], capacity) < 0:
                finding('unallocated_quantity', link.move_line_id.id, 'uncertain', 'Part of this actual source contribution remains unallocated for manager review.')
        # Other journeys' allocations must never be reused.
        all_links = self.env['gt.transit.move.link'].sudo().search([('move_line_id', 'in', [c[0].id for c in contributions]), ('reconciliation_id', '!=', journey.id)])
        external = defaultdict(float)
        for link in all_links:
            external[link.move_line_id.id] += link.normalized_quantity
        safe = []
        for contribution in contributions:
            ml, kind, qty, method, link = contribution
            if ml.product_id.uom_id.compare(qty + external[ml.id], self._quantity(ml)) > 0:
                finding('ambiguous_attribution', ml.id, 'uncertain', 'Source capacity is allocated elsewhere; contribution withheld.')
                continue
            safe.append(contribution)
        contributions = safe
        return contributions, accepted

    def _calculate(self, journey, moves, dispatches, anchors):
        warnings = {}
        def finding(code, key, severity, detail):
            warnings[code + ':' + str(key)] = {'code': code, 'severity': severity, 'detail': detail}

        manual = journey.move_link_ids.filtered(lambda l: l.attribution_method == 'manual')
        related_manual = self.env['gt.transit.move.link'].sudo().search([
            ('move_id', 'in', moves.ids), ('attribution_method', '=', 'manual')], order='id')
        revision = digest([self._snapshot(moves),
            [(l.id, l.reconciliation_id.id, l.move_line_id.id, l.normalized_quantity, l.review_reference) for l in related_manual],
            journey.source_warehouse_id.id, journey.destination_warehouse_id.id, journey.transit_location_id.id,
            journey.source_warehouse_id.view_location_id.id, journey.destination_warehouse_id.view_location_id.id,
            self._warehouse_signature(moves, journey.company_id),
            self.env['decimal.precision'].precision_get('Product Unit')])
        if set(journey.source_move_ids.ids) != set(moves.ids):
            journey.sudo().write({'source_move_ids': [(6, 0, moves.ids)]})
        if revision == journey.source_revision:
            return
        # Lock all source identities before allocation checks, in deterministic order.
        ml_ids = sorted(moves.move_line_ids.ids)
        if ml_ids:
            self.env.cr.execute('SELECT id FROM stock_move_line WHERE id IN %s ORDER BY id FOR UPDATE', [tuple(ml_ids)])
        contributions, accepted = self._attribute(journey, moves, dispatches, manual, finding)
        grouped = defaultdict(list)
        for c in contributions:
            ml = c[0]
            grouped[(ml.product_id.id, ml.lot_id.id, ml.owner_id.id)].append(c)
        owner_sets = defaultdict(lambda: defaultdict(set))
        for ml, kind, qty, method, link in contributions:
            if kind in ('dispatch', 'receipt'):
                owner_sets[(ml.product_id.id, ml.lot_id.id)][kind].add(ml.owner_id.id)
        for identity, owners in owner_sets.items():
            if owners['dispatch'] and owners['receipt'] - owners['dispatch']:
                finding('owner_mismatch', str(identity), 'difference', 'Actual dispatch and receipt owners differ; identities remain separate.')
        # Deactivate obsolete chain allocations; retain their source snapshots.
        journey.move_link_ids.filtered(lambda l: l.attribution_method == 'chain').sudo().write({'active': False})
        old_lines = {(l.product_id.id, l.lot_id.id, l.owner_id.id): l for l in journey.line_ids}
        has_dispatch = has_receipt = outstanding = difference = False
        for key in sorted(set(grouped) | set(old_lines)):
            entries = grouped[key]
            line = old_lines.get(key)
            product = self.env['product.product'].browse(key[0])
            if not line:
                line = self.env['gt.transit.reconciliation.line'].sudo().with_context({}).create({'reconciliation_id': journey.id,
                    'product_id': key[0], 'lot_id': key[1], 'owner_id': key[2], 'uom_id': product.uom_id.id})
            totals = defaultdict(float)
            for ml, kind, qty, method, manual_link in entries:
                totals[kind] += qty
                if method == 'chain':
                    allocation_key = '%s:%s:%s' % (journey.id, ml.id, kind)
                    link = self.env['gt.transit.move.link'].sudo().with_context(active_test=False).search([('company_id', '=', journey.company_id.id), ('allocation_key', '=', allocation_key)])
                    vals = {'reconciliation_id': journey.id, 'line_id': line.id, 'move_id': ml.move_id.id,
                        'move_line_id': ml.id, 'source_uom_id': ml.uom_id.id, 'normalized_quantity': qty,
                        'original_quantity': ml.quantity, 'contribution_type': kind, 'attribution_method': 'chain',
                        'movement_at': ml.move_id.date, 'source_revision': revision, 'allocation_key': allocation_key,
                        'source_location_id': ml.location_id.id, 'destination_location_id': ml.location_dest_id.id, 'active': True}
                    link.write(vals) if link else self.env['gt.transit.move.link'].sudo().with_context({}).create(vals)
            quantities = physical_quantities(product.uom_id, totals['dispatch'], totals['receipt'],
                totals['dispatch_reversal'], totals['receipt_reversal'])
            nd, nr = quantities['net_dispatched'], quantities['net_received']
            delta = product.uom_id.compare(nd, nr)
            invalid = product.uom_id.compare(nd, 0) < 0 or product.uom_id.compare(nr, 0) < 0
            if invalid:
                finding('invalid_reversal', str(key), 'difference', 'Reversal exceeds original identity quantity; negative net remains visible.')
            if bool(product.tracking) and not key[1]:
                finding('missing_tracking', str(key), 'difference', 'Actual movement is missing required lot or serial.')
            if product.tracking == 'serial' and any(product.uom_id.compare(totals[k], 1) for k in totals if not product.uom_id.is_zero(totals[k])):
                finding('duplicate_serial', str(key), 'difference', 'Duplicate or invalid serial quantity contributions.')
            if delta:
                code = 'outstanding' if delta > 0 else 'excess_receipt'
                severity = 'pending' if delta > 0 else 'difference'
                if bool(product.tracking):
                    code = ('missing_' if delta > 0 else 'unexpected_') + product.tracking
                    # Missing tracked stock alone can still be normally in transit.
                    severity = 'difference' if delta < 0 else 'pending'
                finding(code, str(key), severity, 'Identity %s: net dispatched %s, net received %s.' % (key, nd, nr))
            has_dispatch |= bool(totals['dispatch'])
            has_receipt |= bool(totals['receipt'])
            outstanding |= delta > 0
            difference |= delta < 0 or invalid
            line.sudo().write({'gross_dispatched': totals['dispatch'], 'gross_received': totals['receipt'],
                'dispatch_reversals': totals['dispatch_reversal'], 'receipt_reversals': totals['receipt_reversal'],
                'ambiguous': True, 'invalid_source': invalid, 'matching_status': 'unmatched',
                # Earliest possible age only: no invented FIFO aging of pooled stock.
                'outstanding_since': min((c[0].move_id.date for c in entries if c[1] == 'dispatch'), default=False) if delta > 0 else False})
        if outstanding and any(m.state == 'cancel' and accepted.get(m.id) == 'receipt' for m in moves):
            finding('cancelled_receipt_shortage', 'journey', 'difference', 'Cancelled destination demand leaves physically outstanding stock.')
        if not accepted and moves.filtered(lambda m: m.state == 'done'):
            finding('missing_linkage', 'journey', 'uncertain', 'No attributable boundary chain.')
        uncertain = any(f['severity'] == 'uncertain' for f in warnings.values())
        difference |= any(f['severity'] == 'difference' for f in warnings.values())
        status = ('unmatched' if uncertain else 'difference_detected' if difference else
            'partially_received' if has_receipt and outstanding else 'in_transit' if has_dispatch and not has_receipt and outstanding else
            'matched' if has_dispatch else 'cancelled_before_dispatch' if all(m.state == 'cancel' for m in dispatches) else 'pending_dispatch')
        actual_boundaries = moves.filtered(lambda m: m.state == 'done' and self._boundary(m) and not m.product_id.uom_id.is_zero(m.quantity_product_uom))
        if dispatches and not actual_boundaries:
            status = 'cancelled_before_dispatch' if all(m.state == 'cancel' for m in dispatches) else 'pending_dispatch'
        for line in journey.line_ids:
            line.sudo().write({'ambiguous': uncertain or line.uom_id.compare(line.net_dispatched, 0) < 0 or line.uom_id.compare(line.net_received, 0) < 0,
                'matching_status': 'unmatched' if uncertain else 'difference' if line.uom_id.compare(line.net_dispatched, line.net_received) or difference else 'matched'})
        findings = self.env['gt.transit.finding'].sudo().with_context(active_test=False).search([('reconciliation_id', '=', journey.id)])
        by_key = {f.key: f for f in findings}
        for key, vals in warnings.items():
            vals = dict(vals, active=True, source_revision=revision)
            by_key[key].write(vals) if key in by_key else self.env['gt.transit.finding'].sudo().with_context({}).create(dict(vals, key=key, reconciliation_id=journey.id))
        findings.filtered(lambda f: f.key not in warnings and f.active).write({'active': False})
        prior = journey.source_revision
        first_dispatch = min((m.date for m in dispatches if m.state == 'done'), default=False)
        journey.sudo().write({'physical_status': status, 'source_revision': revision,
            'last_sync_at': fields.Datetime.now(), 'sync_warning': '\n'.join(f['detail'] for f in warnings.values()),
            'dispatch_picking_ids': [(6, 0, dispatches.picking_id.ids)],
            'receipt_picking_ids': [(6, 0, moves.filtered(lambda m: accepted.get(m.id) == 'receipt').picking_id.ids)],
            'first_dispatch_at': first_dispatch,
            'responsible_id': journey.route_policy_id.responsible_id.id or journey.responsible_id.id,
            'last_receipt_at': max((m.date for m in moves if m.state == 'done' and accepted.get(m.id) == 'receipt'), default=False)})
        self.env['gt.transit.audit']._record_event(journey, 'synchronized', 'Source facts recalculated atomically.',
            prior, json.dumps(self._snapshot(moves), default=str))


class Reconciliation(models.Model):
    _inherit = 'gt.transit.reconciliation'
    anchor_move_id = fields.Many2one('stock.move', check_company=True, index=True, ondelete='restrict')
    finding_ids = fields.One2many('gt.transit.finding', 'reconciliation_id')
    source_move_ids = fields.Many2many('stock.move', 'gt_transit_journey_source_move_rel',
        check_company=True, string='Reviewed source chain')

    def action_refresh(self):
        self.ensure_one()
        engine = self.env['gt.transit.engine']
        engine._authorize(self.company_id, self)
        if not self.anchor_move_id:
            raise UserError('Legacy journey requires a verified immutable movement anchor.')
        engine._sync_moves(self.anchor_move_id | self.source_move_ids | self.move_link_ids.move_id, self)
        return True

    def action_manual_match(self):
        self.ensure_one()
        self.env['gt.transit.engine']._authorize(self.company_id, self)
        return {'type': 'ir.actions.act_window', 'name': 'Review Movement Attribution', 'res_model': 'gt.transit.match.wizard',
            'view_mode': 'form', 'target': 'new', 'context': {'default_reconciliation_id': self.id}}

    def action_dispatch_pickings(self):
        self.ensure_one()
        self.check_access('read')
        self.dispatch_picking_ids.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'stock.picking', 'view_mode': 'list,form', 'domain': [('id', 'in', self.dispatch_picking_ids.ids)]}

    def action_receipt_pickings(self):
        self.ensure_one()
        self.check_access('read')
        self.receipt_picking_ids.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'stock.picking', 'view_mode': 'list,form', 'domain': [('id', 'in', self.receipt_picking_ids.ids)]}

    def action_review_unmatched(self):
        self.ensure_one()
        self.env['gt.transit.engine']._authorize(self.company_id, self)
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.finding', 'view_mode': 'list,form',
            'domain': [('reconciliation_id', '=', self.id), ('severity', '=', 'uncertain')]}


class Picking(models.Model):
    _inherit = 'stock.picking'
    transit_sync_eligible = fields.Boolean(compute='_compute_transit_sync_eligible')

    @api.depends('move_ids.location_id', 'move_ids.location_dest_id')
    def _compute_transit_sync_eligible(self):
        for picking in self:
            picking.transit_sync_eligible = any(self.env['gt.transit.engine']._boundary(m) for m in picking.move_ids)

    def action_transit_synchronize(self):
        self.ensure_one()
        engine = self.env['gt.transit.engine']
        engine._authorize(self.company_id, self)
        documents = engine._sync_moves(self.move_ids)
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.reconciliation',
            'view_mode': 'list,form', 'domain': [('id', 'in', documents.ids)]}
