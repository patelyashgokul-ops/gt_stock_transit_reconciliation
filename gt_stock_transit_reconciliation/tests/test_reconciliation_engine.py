from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from .common import TransitCase


class TestReconciliationEngine(TransitCase):
    def sync(self, move):
        return self.env['gt.transit.engine'].with_user(self.manager)._sync_moves(move.with_user(self.manager))

    def pair(self, dispatch_qty=100, receipt_qty=100, product=None, dispatch_lot=None, receipt_lot=None):
        product = product or self.product
        d = self.completed_move(product, self.wa.lot_stock_id, self.company_transit, dispatch_qty, dispatch_lot)
        r = self.completed_move(product, self.company_transit, self.w2.lot_stock_id, receipt_qty, receipt_lot)
        r.move_orig_ids = d
        return d, r

    def planned_receipt(self, d, quantity=100):
        return self.env['stock.move'].create({'company_id': self.a.id, 'product_id':d.product_id.id,
            'uom_id':d.uom_id.id, 'product_uom_qty':quantity, 'location_id':d.location_dest_id.id,
            'location_dest_id':self.w2.lot_stock_id.id, 'move_orig_ids':[Command.link(d.id)]})

    def test_p2_01_02_10_dispatch_receipt_matched(self):
        d, r = self.pair()
        j = self.sync(d)
        self.assertEqual(j.physical_status, 'matched')
        self.assertEqual(j.move_link_ids.move_id, d | r)
        self.assertEqual(j.line_ids.net_dispatched, 100)
        self.assertEqual(j.line_ids.net_received, 100)

    def test_p2_03_04_05_06_exclusions(self):
        customer = self.env.ref('stock.stock_location_customers')
        supplier = self.env.ref('stock.stock_location_suppliers')
        for source, dest in [(self.wa.lot_stock_id, customer), (supplier, self.wa.lot_stock_id),
                             (self.wa.lot_stock_id, self.wa.wh_output_stock_loc_id),
                             (self.wa.lot_stock_id, self.w2.lot_stock_id)]:
            move = self.completed_move(self.product, source, dest)
            with self.assertRaises(UserError):
                self.sync(move)

    def test_p2_07_08_reserved_and_draft_receipt(self):
        d = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 80)
        r = self.planned_receipt(d)
        j = self.sync(d)
        self.assertEqual(j.physical_status, 'in_transit')
        self.assertEqual(j.line_ids.outstanding, 80)
        r._action_confirm()
        r._action_assign()
        j.action_refresh()
        self.assertEqual(j.line_ids.gross_received, 0)

    def test_p2_09_13_partial_dispatch(self):
        d, r = self.pair(80, 80)
        # Demand is informational and not used as a physical contribution.
        d.product_uom_qty = 100
        j = self.sync(d)
        self.assertEqual(j.line_ids.net_dispatched, 80)
        self.assertEqual(j.line_ids.outstanding, 0)
        self.assertEqual(j.physical_status, 'matched')

    def test_p2_11_12_multiple_partial_receipts(self):
        d, r = self.pair(100, 60)
        j = self.sync(d)
        self.assertEqual(j.physical_status, 'partially_received')
        self.assertEqual(j.line_ids.outstanding, 40)
        for qty, expected in [(25, 15), (15, 0)]:
            extra = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, qty)
            extra.move_orig_ids = d
            j.action_refresh()
            self.assertEqual(j.line_ids.outstanding, expected)
        self.assertEqual(j.physical_status, 'matched')

    def test_p2_18_excess_receipt(self):
        d, r = self.pair(100, 105)
        j = self.sync(d)
        self.assertEqual(j.physical_status, 'difference_detected')
        self.assertEqual(j.line_ids.excess, 5)

    def test_p2_19_products_independent(self):
        d, r = self.pair(3, 2)
        other = self.env['product.product'].create({'name':'Other', 'is_storable':True})
        d2, r2 = self.pair(2, 3, other)
        # One standard dispatch picking explicitly groups product journeys.
        p = self.env['stock.picking'].create({'picking_type_id':self.wa.int_type_id.id, 'location_id':self.wa.lot_stock_id.id, 'location_dest_id':self.company_transit.id})
        (d | d2).picking_id = p
        j = self.sync(d)
        self.assertEqual(len(j.line_ids), 2)
        self.assertEqual(j.physical_status, 'difference_detected')

    def test_p2_20_lot_identity(self):
        lots = self.env['stock.lot'].create([{'name':name, 'product_id':self.lot_product.id, 'company_id':self.a.id} for name in ['L001','L002']])
        d, r = self.pair(50, 40, self.lot_product, lots[0], lots[0])
        d2, r2 = self.pair(50, 60, self.lot_product, lots[1], lots[1])
        p = self.env['stock.picking'].create({'picking_type_id':self.wa.int_type_id.id, 'location_id':self.wa.lot_stock_id.id, 'location_dest_id':self.company_transit.id})
        (d | d2).picking_id = p
        j = self.sync(d)
        self.assertEqual(sorted(j.line_ids.mapped('outstanding')), [0,10])
        self.assertEqual(sorted(j.line_ids.mapped('excess')), [0,10])
        self.assertEqual(j.physical_status, 'difference_detected')

    def test_p2_21_22_serial_mismatch(self):
        lots = self.env['stock.lot'].create([{'name':name, 'product_id':self.serial_product.id, 'company_id':self.a.id} for name in ['SN003','SN004']])
        d, r = self.pair(1, 1, self.serial_product, lots[0], lots[1])
        j = self.sync(d)
        self.assertEqual(j.physical_status, 'difference_detected')
        self.assertEqual(set(j.finding_ids.mapped('code')), {'missing_serial','unexpected_serial'})

    def test_p2_24_25_26_uom_conversion_rounding(self):
        engine = self.env['gt.transit.engine']
        self.assertTrue(engine._uom_valid(self.pack_uom, self.product.uom_id))
        self.assertEqual(self.pack_uom._compute_quantity(2, self.product.uom_id, round=False), 12)
        unrelated = self.env['uom.uom'].create({'name':'Unrelated reference'})
        self.assertFalse(engine._uom_valid(unrelated, self.product.uom_id))
        d, r = self.pair(12, 12.00000001)
        j = self.sync(d)
        self.assertEqual(j.physical_status, 'matched')
        self.assertEqual(j.line_ids.excess, 0)

    def test_p2_27_dispatch_reversal(self):
        d, r = self.pair(100, 90)
        rev = self.completed_move(self.product, self.company_transit, self.wa.lot_stock_id, 10)
        rev.origin_returned_move_id = d
        j = self.sync(d)
        self.assertEqual(j.line_ids.net_dispatched, 90)
        self.assertEqual(j.physical_status, 'matched')

    def test_p2_28_receipt_reversal(self):
        d, r = self.pair(100, 90)
        rev = self.completed_move(self.product, self.w2.lot_stock_id, self.company_transit, 5)
        rev.origin_returned_move_id = r
        j = self.sync(d)
        self.assertEqual(j.line_ids.net_received, 85)
        self.assertEqual(j.line_ids.outstanding, 15)

    def test_p2_29_independent_reverse(self):
        d, r = self.pair()
        reverse = self.completed_move(self.product, self.w2.lot_stock_id, self.company_transit, 5)
        receipt = self.completed_move(self.product, self.company_transit, self.wa.lot_stock_id, 5)
        receipt.move_orig_ids = reverse
        j = self.sync(d)
        j2 = self.sync(reverse)
        self.assertNotEqual(j, j2)
        self.assertEqual(j.line_ids.dispatch_reversals, 0)

    def test_p2_30_excess_reversal_visible(self):
        d, r = self.pair(10, 10)
        rev = self.completed_move(self.product, self.company_transit, self.wa.lot_stock_id, 11)
        rev.origin_returned_move_id = d
        j = self.sync(d)
        self.assertEqual(j.physical_status, 'difference_detected')
        self.assertEqual(j.line_ids.net_dispatched, -1)
        self.assertIn('invalid_reversal', j.finding_ids.mapped('code'))

    def test_p2_31_unsupported_return(self):
        d, r = self.pair()
        rev = self.completed_move(self.product, self.w2.lot_stock_id, self.wa.lot_stock_id, 5)
        rev.origin_returned_move_id = r
        j = self.sync(d)
        self.assertEqual(j.physical_status, 'unmatched')
        self.assertEqual(j.line_ids.net_received, 100)

    def test_p2_32_33_missing_linkage_no_guess(self):
        d, r = self.pair()
        r.move_orig_ids = False
        self.env['gt.transit.route.policy'].create({'name':'Explicit route', 'company_id':self.a.id,
            'source_warehouse_id':self.wa.id, 'destination_warehouse_id':self.w2.id,
            'transit_location_id':self.company_transit.id, 'duration_hours':4})
        j = self.sync(d)
        self.assertEqual(j.physical_status, 'unmatched')
        self.assertEqual(j.line_ids.gross_received, 0)
        self.assertNotIn(r, j.move_link_ids.move_id)

    def test_p2_34_merged_chain_preserves_anchors(self):
        d, r = self.pair(10, 10)
        j = self.sync(d)
        d2 = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 10)
        r.move_orig_ids |= d2
        docs = self.sync(d)
        self.assertEqual(len(docs), 2)
        self.assertIn(j, docs)
        self.assertEqual(set(docs.mapped('physical_status')), {'unmatched'})
        self.assertFalse(docs.move_link_ids.filtered(lambda l:l.contribution_type == 'receipt'))

    def test_p2_35_circular_graph(self):
        d, r = self.pair()
        d.move_orig_ids = r
        self.assertEqual(len(self.env['gt.transit.engine'].with_user(self.manager)._graph(d.with_user(self.manager),self.a.with_user(self.manager))),2)

    def test_p2_41_42_50_55_idempotency_revision(self):
        d, r = self.pair()
        j = self.sync(d)
        before = (j.source_revision, j.move_link_ids.ids, j.line_ids.ids, j.finding_ids.ids,
                  self.env['gt.transit.audit'].search_count([('reconciliation_id','=',j.id)]), j.last_sync_at)
        self.assertEqual(self.sync(d), j)
        after = (j.source_revision, j.move_link_ids.ids, j.line_ids.ids, j.finding_ids.ids,
                 self.env['gt.transit.audit'].search_count([('reconciliation_id','=',j.id)]), j.last_sync_at)
        self.assertEqual(before, after)
        self.assertEqual(j.line_ids.gross_received, 100)
        r.date = '2026-12-01 12:00:00'
        j.action_refresh()
        self.assertNotEqual(j.source_revision, before[0])

    def test_p2_46_47_company_scope(self):
        d, r = self.pair()
        # Controlled anomaly: normal Odoo operations prohibit a cross-company edge.
        self.env.cr.execute('UPDATE stock_move SET company_id=%s WHERE id=%s', [self.b.id,r.id])
        self.env.invalidate_all()
        with self.assertRaises(AccessError):
            self.sync(d)

    def test_p2_48_public_rpc_security(self):
        from odoo.service.model import call_kw
        d, r = self.pair()
        j = self.sync(d)
        with self.assertRaises(AccessError):
            call_kw(j.with_user(self.user), 'action_refresh', [[j.id]], {})
        with self.assertRaises(AccessError):
            j.with_user(self.user).action_manual_match()

    def test_p2_49_atomic_failure(self):
        d, r = self.pair()
        count = self.env['gt.transit.reconciliation'].search_count([])
        cls = type(self.env['gt.transit.engine'])
        with patch.object(cls, '_calculate', side_effect=ValidationError('Controlled persistence failure')):
            with self.assertRaises(ValidationError):
                self.sync(d)
        self.assertEqual(self.env['gt.transit.reconciliation'].search_count([]), count)

    def test_p2_52_53_54_stock_invariants(self):
        d, r = self.pair()
        def snapshot():
            result = [self.env['stock.move'].search([]).ids,
                self.env['stock.quant'].search([]).read(['quantity','reserved_quantity','product_id','location_id','lot_id','owner_id'])]
            if 'account.move' in self.env.registry:
                result.append(self.env['account.move'].search([]).ids)
            if 'stock.valuation.layer' in self.env.registry:
                result.append(self.env['stock.valuation.layer'].search([]).ids)
            return result
        before = snapshot()
        j = self.sync(d)
        j.action_refresh()
        self.assertEqual(snapshot(), before)

    def test_p2_58_case_metadata_independent(self):
        d, r = self.pair(10,5)
        j = self.sync(d)
        case = self.env['gt.transit.discrepancy'].create({'reconciliation_id':j.id, 'discrepancy_type':'other'})
        # Controlled future Phase 3 metadata fixture; ordinary RPC cannot set it.
        self.env.cr.execute("UPDATE gt_transit_discrepancy SET status='resolved' WHERE id=%s", [case.id])
        case.invalidate_recordset()
        j.action_refresh()
        self.assertEqual(j.physical_status, 'partially_received')
