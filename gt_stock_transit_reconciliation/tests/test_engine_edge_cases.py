"""Adversarial business cases supplementing the Phase 1 stock fixtures."""
from odoo import Command
from odoo.exceptions import AccessError, ValidationError
from .common import TransitCase


class TestEngineEdgeCases(TransitCase):
    def sync(self, move):
        return self.env['gt.transit.engine'].with_user(self.manager)._sync_moves(move.with_user(self.manager))

    def pair(self, quantity=10, received=10, product=None, lot=None):
        product = product or self.product
        d = self.completed_move(product, self.wa.lot_stock_id, self.company_transit, quantity, lot)
        r = self.completed_move(product, self.company_transit, self.w2.lot_stock_id, received, lot)
        r.move_orig_ids = d
        return d, r

    def planned_receipt(self, dispatch):
        return self.env['stock.move'].create({'company_id': self.a.id, 'product_id': dispatch.product_id.id,
            'uom_id': dispatch.product_id.uom_id.id, 'product_uom_qty': 10,
            'location_id': self.company_transit.id, 'location_dest_id': self.w2.lot_stock_id.id,
            'move_orig_ids': [Command.link(dispatch.id)]})

    def unlinked(self):
        dispatch, receipt = self.pair()
        receipt.move_orig_ids = False
        self.env['gt.transit.route.policy'].create({'name': 'Explicit evidence route', 'company_id': self.a.id,
            'source_warehouse_id': self.wa.id, 'destination_warehouse_id': self.w2.id,
            'transit_location_id': self.company_transit.id, 'duration_hours': 4})
        return dispatch, receipt, self.sync(dispatch)

    def wizard(self, journey, receipt, quantity=10):
        return self.env['gt.transit.match.wizard'].with_user(self.manager).create({
            'reconciliation_id': journey.id, 'move_line_id': receipt.move_line_ids.id,
            'quantity': quantity, 'justification': 'Carrier and source stock evidence reviewed.'})

    def test_missing_destination_persists_review_facts(self):
        dispatch = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 10)
        journey = self.sync(dispatch)
        self.assertEqual(journey.physical_status, 'unmatched')
        self.assertFalse(journey.destination_warehouse_id)
        self.assertEqual(journey.line_ids.net_dispatched, 10)
        self.assertTrue(journey.finding_ids)

    def test_full_dispatch_reversal_has_no_stock_in_transit(self):
        dispatch = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 10)
        self.planned_receipt(dispatch)
        reverse = self.completed_move(self.product, self.company_transit, self.wa.lot_stock_id, 10)
        reverse.origin_returned_move_id = dispatch
        journey = self.sync(dispatch)
        self.assertEqual(journey.line_ids.net_dispatched, 0)
        self.assertEqual(journey.line_ids.outstanding, 0)
        self.assertEqual(journey.physical_status, 'matched')

    def test_fractional_actual_serial_requires_review(self):
        lot = self.env['stock.lot'].create({'name': 'EDGE-SERIAL', 'product_id': self.serial_product.id,
                                           'company_id': self.a.id})
        dispatch, receipt = self.pair(1, 1, self.serial_product, lot)
        # Normal validation refuses fractional serials. Isolate a legacy-source
        # anomaly with SQL; it is not evidence about a normal stock workflow.
        self.env.flush_all()
        self.env.cr.execute('UPDATE stock_move_line SET quantity=0.5 WHERE move_id IN %s',
                            [tuple((dispatch | receipt).ids)])
        self.env.cr.execute('UPDATE stock_move SET quantity=0.5 WHERE id IN %s',
                            [tuple((dispatch | receipt).ids)])
        self.env.invalidate_all(flush=False)
        journey = self.sync(dispatch)
        self.assertEqual(journey.physical_status, 'difference_detected')
        self.assertTrue(journey.finding_ids.filtered(lambda f: 'serial' in f.code))

    def test_partial_manual_allocation_preserves_unallocated_warning(self):
        dispatch, receipt, journey = self.unlinked()
        wizard = self.wizard(journey, receipt, 6)
        wizard.action_preview()
        wizard.action_confirm()
        self.assertEqual(journey.line_ids.net_received, 6)
        self.assertEqual(journey.physical_status, 'unmatched')
        self.assertIn('unallocated_quantity', journey.finding_ids.mapped('code'))
        self.assertEqual(receipt.quantity, 10)

    def test_preview_detects_unsynchronized_other_source_change(self):
        dispatch, receipt, journey = self.unlinked()
        wizard = self.wizard(journey, receipt)
        wizard.action_preview()
        dispatch.date = '2026-12-01 09:00:00'
        with self.assertRaises(ValidationError):
            wizard.action_confirm()
        self.assertFalse(journey.move_link_ids.filtered(lambda l: l.attribution_method == 'manual'))

    def test_expected_route_policy_is_captured(self):
        dispatch, receipt, journey = self.unlinked()
        policy = self.env['gt.transit.route.policy'].search([('name', '=', 'Explicit evidence route')])
        policy.responsible_id = self.manager
        journey.with_user(self.manager).action_refresh()
        self.assertEqual(journey.route_policy_id, policy)
        self.assertEqual(journey.responsible_id, self.manager)

    def test_audit_timestamp_cannot_be_forged_through_context(self):
        dispatch, receipt = self.pair()
        journey = self.sync(dispatch)
        event = self.env['gt.transit.audit'].with_user(self.manager).with_context(
            default_occurred_at='2000-01-01 00:00:00')._record_event(journey, 'review_security', 'Timestamp verification')
        self.assertGreater(event.occurred_at.year, 2000)
        self.assertEqual(event.actor_id, self.manager)

    def test_reversed_graph_direction_does_not_prove_receipt(self):
        dispatch, receipt = self.pair()
        receipt.move_orig_ids = False
        # Controlled contradictory graph, impossible as this physical journey's
        # normal pull chain: the receipt is upstream of its alleged dispatch.
        dispatch.move_orig_ids = receipt
        journey = self.sync(dispatch)
        self.assertEqual(journey.physical_status, 'unmatched')
        self.assertEqual(journey.line_ids.gross_received, 0)

    def test_privileged_fact_creation_ignores_context_defaults(self):
        dispatch, receipt = self.pair(10, 5)
        engine = self.env['gt.transit.engine'].with_user(self.manager).with_context(
            default_physical_status='matched', default_source_revision='forged',
            default_gross_dispatched=999, default_gross_received=999,
            default_investigation_status='closed', default_acting_manager_id=self.outsider.id)
        journey = engine._sync_moves(dispatch.with_user(self.manager))
        self.assertEqual(journey.investigation_status, 'none')
        self.assertEqual(journey.line_ids.net_dispatched, 10)
        self.assertEqual(journey.line_ids.net_received, 5)
        self.assertEqual(journey.physical_status, 'partially_received')
        self.assertFalse(journey.move_link_ids.acting_manager_id)

    def test_pending_and_cancelled_without_physical_dispatch(self):
        dispatch = self.env['stock.move'].create({'company_id':self.a.id, 'product_id':self.product.id,
            'uom_id':self.product.uom_id.id,'product_uom_qty':10,
            'location_id':self.wa.lot_stock_id.id,'location_dest_id':self.company_transit.id})
        self.planned_receipt(dispatch)
        journey = self.sync(dispatch)
        self.assertEqual(journey.physical_status,'pending_dispatch')
        self.assertFalse(journey.move_link_ids)
        dispatch._action_cancel()
        journey.action_refresh()
        self.assertEqual(journey.physical_status,'cancelled_before_dispatch')
        self.assertFalse(journey.move_link_ids)

    def test_incompatible_source_uom_is_a_finding(self):
        dispatch, receipt = self.pair()
        unrelated = self.env['uom.uom'].create({'name':'Unrelated source dimension'})
        self.env.flush_all()
        # Legacy-data anomaly: current stock UI offers compatible product units.
        self.env.cr.execute('UPDATE stock_move_line SET uom_id=%s WHERE move_id=%s',[unrelated.id,dispatch.id])
        self.env.invalidate_all(flush=False)
        journey = self.sync(dispatch)
        self.assertEqual(journey.physical_status,'unmatched')
        self.assertIn('invalid_uom_or_quantity',journey.finding_ids.mapped('code'))

    def test_partial_lot_receipt_is_normally_in_transit(self):
        lot = self.env['stock.lot'].create({'name':'PARTIAL-LOT','product_id':self.lot_product.id,'company_id':self.a.id})
        dispatch, receipt = self.pair(10,6,self.lot_product,lot)
        journey = self.sync(dispatch)
        self.assertEqual(journey.physical_status,'partially_received')
        self.assertEqual(journey.line_ids.outstanding,4)
        self.assertEqual(set(journey.finding_ids.mapped('severity')),{'pending'})

    def test_manual_matching_rejects_invalid_actual_serial_capacity(self):
        lot = self.env['stock.lot'].create({'name':'INVALID-MANUAL-SERIAL','product_id':self.serial_product.id,'company_id':self.a.id})
        dispatch, receipt = self.pair(1,1,self.serial_product,lot)
        receipt.move_orig_ids = False
        self.env['gt.transit.route.policy'].create({'name':'Serial evidence route','company_id':self.a.id,
            'source_warehouse_id':self.wa.id,'destination_warehouse_id':self.w2.id,
            'transit_location_id':self.company_transit.id,'duration_hours':4})
        journey = self.sync(dispatch)
        self.env.flush_all()
        self.env.cr.execute('UPDATE stock_move_line SET quantity=2 WHERE move_id=%s',[receipt.id])
        self.env.cr.execute('UPDATE stock_move SET quantity=2 WHERE id=%s',[receipt.id])
        self.env.invalidate_all(flush=False)
        with self.assertRaises(ValidationError):
            self.wizard(journey,receipt,1).action_preview()

    def test_owned_matching_wizard_respects_active_company_scope(self):
        from odoo.tests.common import new_test_user
        from odoo.exceptions import AccessError
        manager = new_test_user(self.env,login='wizard_multi_manager',
            groups='gt_stock_transit_reconciliation.group_manager',
            company_id=self.a.id,company_ids=[(6,0,[self.a.id,self.b.id])])
        source = self.env['stock.warehouse'].create({'name':'Wizard B source','code':'WBS','company_id':self.b.id})
        destination = self.env['stock.warehouse'].create({'name':'Wizard B destination','code':'WBD','company_id':self.b.id})
        journey = self.env['gt.transit.reconciliation'].sudo().create({'company_id':self.b.id,
            'source_warehouse_id':source.id,'destination_warehouse_id':destination.id,
            'transit_location_id':self.company_b_transit.id,'identity_key':'wizard-b-scope'})
        dispatch, receipt = self.pair()
        wizard = self.env['gt.transit.match.wizard'].with_user(manager).with_context(allowed_company_ids=[self.a.id,self.b.id]).create({
            'reconciliation_id':journey.id,'move_line_id':receipt.move_line_ids.id,
            'quantity':1,'justification':'Draft scope test; no allocation confirmed.'})
        with self.assertRaises(AccessError):
            wizard.with_context(allowed_company_ids=[self.a.id]).read(['company_id'])
        with self.assertRaises(AccessError):
            wizard.with_context(allowed_company_ids=[self.a.id]).action_confirm()

    def test_orphan_receipt_preserves_anchor_when_dispatch_is_linked(self):
        receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 10)
        journey = self.sync(receipt)
        anchor = journey.identity_key
        self.assertEqual(journey.physical_status, 'unmatched')
        self.assertFalse(journey.source_warehouse_id)
        self.assertEqual(journey.line_ids.net_received, 10)
        dispatch = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 10)
        receipt.move_orig_ids = dispatch
        refreshed = self.sync(dispatch)
        self.assertEqual(refreshed, journey)
        self.assertEqual(journey.identity_key, anchor)
        self.assertEqual(journey.physical_status, 'matched')
        self.assertEqual(self.sync(receipt), journey)

    def test_manual_matching_and_revocation_preserve_all_stock_rows(self):
        dispatch, receipt, journey = self.unlinked()
        def snapshot():
            self.env.flush_all()
            result = {}
            for table in ['stock_move', 'stock_move_line', 'stock_quant', 'stock_valuation_layer',
                          'account_move', 'account_move_line']:
                self.env.cr.execute('SELECT to_regclass(%s)', [table])
                if self.env.cr.fetchone()[0]:
                    # Table names are fixed literals in this test, never RPC data.
                    self.env.cr.execute("SELECT md5(coalesce(string_agg(row_to_json(t)::text, '' ORDER BY id), '')) FROM " + table + ' t')
                    result[table] = self.env.cr.fetchone()[0]
            return result
        before = snapshot()
        wizard = self.wizard(journey, receipt)
        wizard.action_preview()
        wizard.action_confirm()
        self.assertEqual(snapshot(), before)
        manual = journey.move_link_ids.filtered(lambda link: link.attribution_method == 'manual')
        revoke = self.wizard(journey, receipt)
        revoke.revoke_link_id = manual
        revoke.action_preview()
        revoke.action_confirm()
        self.assertEqual(snapshot(), before)
        self.assertFalse(manual.active)

    def test_changed_manual_source_tracking_preserves_review_history(self):
        lots = self.env['stock.lot'].create([{'name': name, 'product_id': self.lot_product.id,
            'company_id': self.a.id} for name in ['REVIEW-ORIGINAL', 'REVIEW-CHANGED']])
        dispatch, receipt = self.pair(10, 10, self.lot_product, lots[0])
        receipt.move_orig_ids = False
        self.env['gt.transit.route.policy'].create({'name': 'Tracked reviewed route', 'company_id': self.a.id,
            'source_warehouse_id': self.wa.id, 'destination_warehouse_id': self.w2.id,
            'transit_location_id': self.company_transit.id, 'duration_hours': 4})
        journey = self.sync(dispatch)
        wizard = self.wizard(journey, receipt)
        wizard.action_preview()
        wizard.action_confirm()
        manual = journey.move_link_ids.filtered(lambda link: link.attribution_method == 'manual')
        self.env.flush_all()
        # Controlled legacy-source correction: preserve actual historical decision
        # while the current source line acquires a contradictory lot identity.
        self.env.cr.execute('UPDATE stock_move_line SET lot_id=%s WHERE id=%s', [lots[1].id, receipt.move_line_ids.id])
        self.env.invalidate_all(flush=False)
        journey.with_user(self.manager).action_refresh()
        self.assertEqual(journey.physical_status, 'unmatched')
        self.assertIn('manual_conflict', journey.finding_ids.mapped('code'))
        self.assertEqual(manual.lot_id, lots[0])
        self.assertEqual(manual.review_reference, wizard.justification)

    def test_changed_uom_ancestry_changes_revision_and_withholds_source(self):
        dispatch, receipt = self.pair()
        journey = self.sync(dispatch)
        revision = journey.source_revision
        unrelated = self.env['uom.uom'].create({'name': 'Incompatible edge root'})
        equivalent = self.env['uom.uom'].create({'name': 'Edge alternate unit',
            'relative_uom_id': self.product.uom_id.id, 'relative_factor': 1})
        dispatch.move_line_ids.uom_id = equivalent
        journey.with_user(self.manager).action_refresh()
        self.assertEqual(journey.physical_status, 'matched')
        revision = journey.source_revision
        # Equal factors do not make distinct UoM ancestry compatible.
        equivalent.relative_uom_id = unrelated
        journey.with_user(self.manager).action_refresh()
        self.assertNotEqual(journey.source_revision, revision)
        self.assertEqual(journey.physical_status, 'unmatched')
        self.assertIn('invalid_uom_or_quantity', journey.finding_ids.mapped('code'))

    def test_cancelled_return_demand_is_not_a_cancelled_receipt_shortage(self):
        dispatch = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 10)
        self.planned_receipt(dispatch)
        cancelled_return = self.env['stock.move'].create({'company_id': self.a.id,
            'product_id': self.product.id, 'uom_id': self.product.uom_id.id, 'product_uom_qty': 10,
            'location_id': self.company_transit.id, 'location_dest_id': self.wa.lot_stock_id.id,
            'origin_returned_move_id': dispatch.id})
        cancelled_return._action_cancel()
        journey = self.sync(dispatch)
        self.assertEqual(journey.physical_status, 'in_transit')
        self.assertEqual(journey.line_ids.outstanding, 10)
        self.assertNotIn('cancelled_receipt_shortage', journey.finding_ids.mapped('code'))

    def test_same_shipment_multiple_transit_boundaries_require_review(self):
        dispatch, receipt = self.pair()
        other_transit = self.env['stock.location'].create({'name': 'Additional boundary',
            'usage': 'transit', 'company_id': self.a.id})
        extra = self.completed_move(self.product, self.wa.lot_stock_id, other_transit, 5)
        extra_receipt = self.completed_move(self.product, other_transit, self.w2.lot_stock_id, 5)
        extra_receipt.move_orig_ids = extra
        picking = self.env['stock.picking'].create({'company_id': self.a.id,
            'picking_type_id': self.wa.int_type_id.id, 'location_id': self.wa.lot_stock_id.id,
            'location_dest_id': self.company_transit.id})
        (dispatch | extra).picking_id = picking
        journey = self.sync(dispatch)
        self.assertEqual(journey.physical_status, 'unmatched')
        # Native picking assignment can align move-level destinations while
        # the actual completed lines retain their different transit boundary.
        # Either representation must preserve an explicit attribution warning.
        self.assertTrue(journey.finding_ids.filtered(lambda finding: finding.severity == 'uncertain'))
        self.assertIn(extra, journey.source_move_ids)

    def test_explicit_manual_partitions_reconcile_only_after_full_allocation(self):
        first = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 6)
        second = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 4)
        receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 10)
        self.env['gt.transit.route.policy'].create({'name': 'Reviewed partition route', 'company_id': self.a.id,
            'source_warehouse_id': self.wa.id, 'destination_warehouse_id': self.w2.id,
            'transit_location_id': self.company_transit.id, 'duration_hours': 4})
        first_journey, second_journey = self.sync(first), self.sync(second)
        for journey, quantity in [(first_journey, 6), (second_journey, 4)]:
            wizard = self.wizard(journey, receipt, quantity)
            wizard.action_preview()
            wizard.action_confirm()
        first_journey.with_user(self.manager).action_refresh()
        self.assertEqual(first_journey.physical_status, 'matched')
        self.assertEqual(second_journey.physical_status, 'matched')
        allocations = self.env['gt.transit.move.link'].search([('move_line_id', '=', receipt.move_line_ids.id)])
        self.assertEqual(sum(allocations.mapped('normalized_quantity')), 10)

    def test_foreign_company_findings_and_manual_sources_are_inaccessible(self):
        warehouses = self.env['stock.warehouse'].create([
            {'name': 'Edge private B source', 'code': 'EB1', 'company_id': self.b.id},
            {'name': 'Edge private B destination', 'code': 'EB2', 'company_id': self.b.id}])
        foreign = self.env['gt.transit.reconciliation'].sudo().create({
            'company_id': self.b.id, 'identity_key': 'edge-foreign',
            'source_warehouse_id': warehouses[0].id, 'destination_warehouse_id': warehouses[1].id,
            'transit_location_id': self.company_b_transit.id})
        finding = self.env['gt.transit.finding'].sudo().create({'reconciliation_id': foreign.id,
            'key': 'private-edge', 'code': 'excess_receipt', 'severity': 'difference', 'detail': 'Private company evidence'})
        with self.assertRaises(AccessError):
            finding.with_user(self.manager).read(['detail'])
        self.assertFalse(self.env['gt.transit.finding'].with_user(self.manager).search([('id', '=', finding.id)]))
        self.assertTrue(finding.with_user(self.multi_user).with_context(
            allowed_company_ids=[self.a.id, self.b.id]).read(['detail']))
        dispatch, receipt, journey = self.unlinked()
        private_move = self.completed_move(self.product, warehouses[0].lot_stock_id, self.location,
                                           1, company=self.b)
        wizard = self.env['gt.transit.match.wizard'].with_user(self.manager).create({
            'reconciliation_id': journey.id, 'move_line_id': private_move.move_line_ids.id,
            'quantity': 1, 'justification': 'Invalid foreign source attempt'})
        with self.assertRaises(AccessError):
            wizard.action_preview()
        self.assertFalse(journey.move_link_ids.filtered(lambda link: link.attribution_method == 'manual'))
