import time
import logging
from odoo import Command
from odoo.exceptions import AccessError
from .common import TransitCase
from .test_reconciliation_engine import TestReconciliationEngine


class TestNativeWorkflows(TransitCase):
    sync = TestReconciliationEngine.sync
    pair = TestReconciliationEngine.pair

    def test_p2_57_60_standard_replenishment_six_steps(self):
        self.wa.delivery_steps = 'pick_pack_ship'
        self.w2.write({'reception_steps':'three_steps', 'resupply_wh_ids':[Command.set(self.wa.ids)]})
        self.product.route_ids = self.w2.resupply_route_ids
        self.env['stock.quant']._update_available_quantity(self.product,self.wa.lot_stock_id,12)
        order = self.env['stock.warehouse.orderpoint'].create({'product_id':self.product.id,
            'location_id':self.w2.lot_stock_id.id,'qty_to_order':12,'trigger':'manual'})
        order.action_replenish()
        chain = self.env['stock.move'].search([('product_id','=',self.product.id),('state','not in',['done','cancel'])])
        self.assertGreaterEqual(len(chain),2)
        for _ in range(6):
            chain = self.env['stock.move'].search([('product_id','=',self.product.id)])
            ready = chain.filtered(lambda m:m.state == 'assigned')
            self.assertEqual(len(ready),1)
            ready.picked = True
            ready._action_done()
        chain = self.env['stock.move'].search([('product_id','=',self.product.id)])
        self.assertEqual(len(chain),6)
        self.assertEqual(set(chain.mapped('state')),{'done'})
        j = self.sync(chain[0])
        self.assertEqual(j.physical_status,'matched')
        self.assertEqual(j.line_ids.net_dispatched,12)
        self.assertEqual(j.line_ids.net_received,12)
        self.assertEqual(len(j.move_link_ids),2)
        self.assertEqual(self.env['stock.quant']._get_available_quantity(self.product,self.w2.lot_stock_id),12)

    def test_p2_24_actual_pack_uom(self):
        d = self.env['stock.move'].create({'company_id':self.a.id,'product_id':self.product.id,
            'uom_id':self.pack_uom.id,'product_uom_qty':2,'location_id':self.wa.lot_stock_id.id,
            'location_dest_id':self.company_transit.id})
        d._action_confirm()
        self.env['stock.move.line'].create({'move_id':d.id,'company_id':self.a.id,
            'product_id':self.product.id,'uom_id':self.pack_uom.id,'quantity':2,
            'location_id':self.wa.lot_stock_id.id,'location_dest_id':self.company_transit.id})
        d.picked = True
        d._action_done()
        r = self.completed_move(self.product,self.company_transit,self.w2.lot_stock_id,12)
        r.move_orig_ids = d
        j = self.sync(d)
        self.assertEqual(j.line_ids.net_dispatched,12)
        self.assertEqual(j.physical_status,'matched')

    def test_p2_23_duplicate_serial_finding(self):
        lot = self.env['stock.lot'].create({'name':'DUPLICATE','product_id':self.serial_product.id,'company_id':self.a.id})
        d,r = self.pair(1,1,self.serial_product,lot,lot)
        # This unusual duplicate source anomaly cannot pass normal serial validation.
        self.env.flush_all()
        self.env.cr.execute('UPDATE stock_move_line SET quantity=2 WHERE move_id=%s',[d.id])
        self.env.cr.execute('UPDATE stock_move SET quantity=2 WHERE id=%s',[d.id])
        self.env.invalidate_all(flush=False)
        j = self.sync(d)
        self.assertEqual(j.physical_status,'difference_detected',j.sync_warning)
        self.assertIn('duplicate_serial',j.finding_ids.mapped('code'))

    def test_p2_56_owner_identity(self):
        d,r = self.pair(10,10)
        owner = self.env['res.partner'].create({'name':'Consignment owner'})
        r.move_line_ids.owner_id = owner
        j = self.sync(d)
        self.assertEqual(len(j.line_ids),2)
        self.assertEqual(j.physical_status,'difference_detected')
        self.assertIn('owner_mismatch',j.finding_ids.mapped('code'))

    def test_p2_47_shared_transit_findings_isolation(self):
        d,r = self.pair(10,12)
        j = self.sync(d)
        finding = j.finding_ids
        self.assertTrue(finding)
        with self.assertRaises(AccessError):
            finding.with_user(self.outsider).read(['detail'])
        warehouse_b = self.env['stock.warehouse'].create({'name':'Private B','code':'PB','company_id':self.b.id})
        private = self.completed_move(self.product,warehouse_b.lot_stock_id,self.location,2,company=self.b)
        self.assertNotIn(private,self.env['stock.move'].with_user(self.manager).search([('location_dest_id','=',self.location.id)]))

    def test_bounded_larger_chain_measurement(self):
        d,r = self.pair(50,1)
        for _ in range(49):
            extra = self.completed_move(self.product,self.company_transit,self.w2.lot_stock_id,1)
            extra.move_orig_ids = d
        start = time.perf_counter()
        j = self.sync(d)
        elapsed = time.perf_counter()-start
        self.assertEqual(j.physical_status,'matched')
        self.assertEqual(len(j.move_link_ids),51)
        logging.getLogger(__name__).info('P2 measurement: 51 completed boundary moves synchronized in %.6f seconds',elapsed)
        start = time.perf_counter()
        j.action_refresh()
        logging.getLogger(__name__).info('P2 measurement: no-op refresh of 51 moves in %.6f seconds',time.perf_counter()-start)
