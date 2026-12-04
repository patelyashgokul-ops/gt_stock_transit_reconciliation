"""Canonical final-release quantities, using native pickings and backorders.

Tracking mismatches and unlinked capacity are controlled isolated movement
fixtures, as documented in their test names, not ordinary customer workflows.
"""
from odoo.tests.common import new_test_user
from .common import TransitCase
from .test_backorders import TestBackorders
from .test_reconciliation_engine import TestReconciliationEngine
from .test_manual_matching import TestManualMatching
from .test_phase3 import TestPhase3


class TestReleaseScenarios(TransitCase):
    isolated_company = True
    picking = TestBackorders.picking
    complete = TestBackorders.complete
    sync = TestReconciliationEngine.sync
    pair = TestReconciliationEngine.pair
    wizard = TestManualMatching.wizard

    def native_pair(self, received, demand=100, dispatched=100):
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, demand)
        dispatch = self.picking(self.wa.lot_stock_id, self.company_transit, demand)
        receipt = self.picking(self.company_transit, self.w2.lot_stock_id, dispatched,
                               origins=dispatch.move_ids, picking_type=self.w2.int_type_id)
        self.complete(dispatch, dispatched)
        self.complete(receipt, received)
        return dispatch, receipt, self.sync(dispatch.move_ids)

    def test_release_a_full_100(self):
        dispatch, receipt, j = self.native_pair(100)
        self.assertEqual((j.line_ids.net_dispatched, j.line_ids.net_received,
                          j.line_ids.outstanding, j.line_ids.excess), (100, 100, 0, 0))
        self.assertEqual(j.physical_status, 'matched')

    def test_release_b_c_native_50_30_20(self):
        dispatch, receipt, j = self.native_pair(50)
        self.assertEqual(j.line_ids.outstanding, 50)
        self.complete(receipt.backorder_ids, 30)
        j.action_refresh()
        self.assertEqual(j.line_ids.outstanding, 20)
        self.complete(receipt.backorder_ids.backorder_ids, 20)
        j.action_refresh()
        links = j.move_link_ids
        j.action_refresh()
        self.assertEqual(j.move_link_ids, links)
        self.assertEqual(j.line_ids.net_received, 100)
        self.assertEqual(j.physical_status, 'matched')

    def test_release_b_e_native_70_cancelled_30(self):
        dispatch, receipt, j = self.native_pair(70)
        self.assertEqual(j.physical_status, 'partially_received')
        self.assertEqual(j.line_ids.outstanding, 30)
        receipt.backorder_ids.action_cancel()
        j.action_refresh()
        self.assertEqual(j.line_ids.net_received, 70)
        self.assertEqual(j.line_ids.outstanding, 30)
        self.assertIn('cancelled_receipt_shortage', j.finding_ids.mapped('code'))

    def test_release_d_native_dispatch_80_demand_100(self):
        dispatch, receipt, j = self.native_pair(80, demand=100, dispatched=80)
        self.assertEqual(sum(dispatch.backorder_ids.move_ids.mapped('product_uom_qty')), 20)
        self.assertEqual(j.line_ids.net_dispatched, 80)
        self.assertEqual(j.line_ids.net_received, 80)
        self.assertEqual(j.line_ids.outstanding, 0)
        self.assertEqual(j.physical_status, 'matched')

    def test_release_f_native_excess_105(self):
        dispatch, receipt, j = self.native_pair(105)
        self.assertEqual(j.line_ids.outstanding, 0)
        self.assertEqual(j.line_ids.excess, 5)
        self.assertEqual(j.physical_status, 'difference_detected')

    def test_release_g_native_dispatch_return_10(self):
        dispatch, receipt, j = self.native_pair(90)
        returned = dispatch._create_return()
        returned.move_ids.product_uom_qty = 10
        returned.action_confirm()
        self.complete(returned, 10)
        j.action_refresh()
        self.assertEqual((j.line_ids.net_dispatched,j.line_ids.net_received,j.line_ids.outstanding),(90,90,0))

    def test_release_h_native_receipt_return_5(self):
        dispatch, receipt, j = self.native_pair(90)
        returned = receipt._create_return()
        returned.move_ids.product_uom_qty = 5
        returned.action_confirm()
        self.complete(returned, 5)
        j.action_refresh()
        self.assertEqual((j.line_ids.net_received,j.line_ids.outstanding),(85,15))

    def test_release_i_native_independent_reverse(self):
        dispatch, receipt, first = self.native_pair(100)
        backward = self.picking(self.w2.lot_stock_id, self.company_transit, 100, picking_type=self.w2.int_type_id)
        arrival = self.picking(self.company_transit, self.wa.lot_stock_id, 100, origins=backward.move_ids)
        self.complete(backward, 100)
        self.complete(arrival, 100)
        second = self.sync(backward.move_ids)
        self.assertNotEqual(first, second)
        self.assertEqual(first.line_ids.dispatch_reversals, 0)

    def test_release_j_controlled_lot_50_50_40_60(self):
        lots=self.env['stock.lot'].create([{'name':name,'product_id':self.lot_product.id,'company_id':self.a.id} for name in ('L001','L002')])
        d1,r1=self.pair(50,40,self.lot_product,lots[0],lots[0])
        d2,r2=self.pair(50,60,self.lot_product,lots[1],lots[1])
        # A shared native picking establishes one dispatch journey.
        picking=self.env['stock.picking'].create({'company_id':self.a.id,'picking_type_id':self.wa.int_type_id.id,
            'location_id':self.wa.lot_stock_id.id,'location_dest_id':self.company_transit.id})
        (d1|d2).picking_id=picking
        j=self.sync(d1)
        self.assertEqual(sum(j.line_ids.mapped('net_dispatched')),100)
        self.assertEqual(sum(j.line_ids.mapped('net_received')),100)
        self.assertEqual(j.line_ids.filtered(lambda l:l.lot_id==lots[0]).outstanding,10)
        self.assertEqual(j.line_ids.filtered(lambda l:l.lot_id==lots[1]).excess,10)
        self.assertNotEqual(j.physical_status,'matched')

    def test_release_k_controlled_serial_001_002_003_004(self):
        lots=self.env['stock.lot'].create([{'name':name,'product_id':self.serial_product.id,'company_id':self.a.id} for name in ('SN001','SN002','SN003','SN004')])
        picking=self.env['stock.picking'].create({'company_id':self.a.id,'picking_type_id':self.wa.int_type_id.id,
            'location_id':self.wa.lot_stock_id.id,'location_dest_id':self.company_transit.id})
        moves=self.env['stock.move']
        for index, received in ((0,0),(1,1),(2,3)):
            d,r=self.pair(1,1,self.serial_product,lots[index],lots[received])
            d.picking_id=picking
            moves |= d
        j=self.sync(moves)
        self.assertEqual(j.line_ids.filtered(lambda l:l.lot_id==lots[2]).outstanding,1)
        self.assertEqual(j.line_ids.filtered(lambda l:l.lot_id==lots[3]).excess,1)
        self.assertNotEqual(j.physical_status,'matched')

    def test_release_l_valid_box_12_reference_units(self):
        box=self.env['uom.uom'].create({'name':'Release box of 12','relative_uom_id':self.product.uom_id.id,'relative_factor':12})
        dispatch=self.env['stock.move'].create({'company_id':self.a.id,'product_id':self.product.id,'uom_id':box.id,
            'product_uom_qty':10,'location_id':self.wa.lot_stock_id.id,'location_dest_id':self.company_transit.id})
        dispatch._action_confirm()
        self.env['stock.move.line'].create({'company_id':self.a.id,'move_id':dispatch.id,'product_id':self.product.id,
            'uom_id':box.id,'quantity':10,'location_id':dispatch.location_id.id,'location_dest_id':dispatch.location_dest_id.id})
        dispatch.picked=True
        dispatch._action_done()
        receipt=self.completed_move(self.product,self.company_transit,self.w2.lot_stock_id,110)
        receipt.move_orig_ids=dispatch
        j=self.sync(dispatch)
        self.assertEqual((j.line_ids.net_dispatched,j.line_ids.outstanding),(120,10))

    def test_release_m_n_controlled_unlinked_manual_capacity(self):
        j,receipt=TestManualMatching.unmatched(self)
        self.assertNotEqual(j.physical_status,'matched')
        wizard=self.wizard(j,receipt)
        wizard.action_preview()
        wizard.action_confirm()
        self.assertEqual(j.physical_status,'matched')
        links=j.move_link_ids.filtered(lambda l:l.attribution_method=='manual')
        self.assertTrue(links)
        self.assertEqual(sum(links.mapped('normalized_quantity')),10)
        self.assertTrue(all(links.mapped('review_reference')))


class TestReleaseFinancial(TransitCase):
    isolated_company=True
    route=TestPhase3.route
    sync=TestPhase3.sync
    case=TestPhase3.case
    prepare=TestPhase3.prepare
    evidence=TestPhase3.evidence

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.reviewer=new_test_user(cls.env,login='release_reviewer',groups='gt_stock_transit_reconciliation.group_manager',company_id=cls.a.id,company_ids=[(6,0,cls.a.ids)])
        cls.reason=cls.env['gt.transit.reason'].with_user(cls.manager).create({'name':'Release documented finding','code':'REL_REASON','evidence_required':True})
        cls.product.with_company(cls.a).standard_price=25

    def test_release_financial_750_250_approval_cost_300_late_zero(self):
        j,dispatch,receipt=self.route(quantity=100,received=70)
        self.assertEqual(j.exposure_ids.filtered('current').value,750)
        extra=self.completed_move(self.product,self.company_transit,self.w2.lot_stock_id,20)
        extra.move_orig_ids=dispatch
        j.action_refresh()
        self.assertEqual(j.exposure_ids.filtered('current').value,250)
        case=self.prepare(self.case(journey=j,quantity=10),quantity=10)
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id,revision=case.case_revision)
        decision=case.current_proposal_id
        self.assertEqual(j.exposure_ids.filtered('current').value,250)
        old=j.exposure_ids.filtered('current')
        self.product.with_company(self.a).standard_price=30
        j.action_refresh()
        self.assertEqual(j.exposure_ids.filtered('current').value,300)
        self.assertTrue(old.exists())
        self.assertFalse(old.current)
        final=self.completed_move(self.product,self.company_transit,self.w2.lot_stock_id,10)
        final.move_orig_ids=dispatch
        j.action_refresh()
        self.assertEqual(j.line_ids.net_received,100)
        self.assertEqual(j.line_ids.outstanding,0)
        self.assertEqual(j.physical_status,'matched')
        self.assertEqual(j.exposure_ids.filtered('current').value,0)
        self.assertEqual(case.status,'reopened')
        self.assertTrue(decision.exists())
