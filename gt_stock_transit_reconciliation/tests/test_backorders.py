from odoo import Command
from .common import TransitCase


class TestBackorders(TransitCase):
    def picking(self, source, dest, qty=100, origins=None, picking_type=None):
        p = self.env['stock.picking'].create({'company_id':self.a.id,
            'picking_type_id':(picking_type or self.wa.int_type_id).id,
            'location_id':source.id, 'location_dest_id':dest.id,
            'move_ids':[Command.create({'company_id':self.a.id,'product_id':self.product.id,
                'uom_id':self.product.uom_id.id,'product_uom_qty':qty,
                'location_id':source.id,'location_dest_id':dest.id,
                'move_orig_ids':[Command.set(origins.ids)] if origins else []})]})
        p.action_confirm()
        return p

    def complete(self, p, qty):
        move = p.move_ids.filtered(lambda m:m.state not in ('done','cancel'))
        move.quantity = qty
        move.picked = True
        result = p.button_validate()
        if isinstance(result,dict) and result.get('res_model') == 'stock.backorder.confirmation':
            self.env['stock.backorder.confirmation'].with_context(result['context']).create({}).process()
        self.assertEqual(p.state,'done')

    def sync(self, p):
        action = p.with_user(self.manager).action_transit_synchronize()
        return self.env['gt.transit.reconciliation'].with_user(self.manager).browse(action['domain'][0][2])

    def test_p2_14_15_dispatch_receipt_backorders(self):
        self.env['stock.quant']._update_available_quantity(self.product,self.wa.lot_stock_id,100)
        p = self.picking(self.wa.lot_stock_id,self.company_transit)
        r = self.picking(self.company_transit,self.w2.lot_stock_id,origins=p.move_ids,picking_type=self.w2.int_type_id)
        self.complete(p,80)
        j = self.sync(p)
        anchor = j.identity_key
        self.assertEqual(j.line_ids.gross_dispatched,80)
        self.complete(r,60)
        j.action_refresh()
        self.assertEqual(j.line_ids.outstanding,20)
        self.complete(p.backorder_ids,20)
        j.action_refresh()
        self.assertEqual(j.identity_key,anchor)
        self.assertEqual(j.line_ids.gross_dispatched,100)
        self.complete(r.backorder_ids,40)
        j.action_refresh()
        self.assertEqual(j.physical_status,'matched')
        self.assertEqual(j.line_ids.gross_received,100)

    def test_p2_16_cancelled_receipt_backorder(self):
        p = self.picking(self.wa.lot_stock_id,self.company_transit)
        r = self.picking(self.company_transit,self.w2.lot_stock_id,origins=p.move_ids,picking_type=self.w2.int_type_id)
        self.complete(p,100)
        self.complete(r,70)
        r.backorder_ids.action_cancel()
        j = self.sync(p)
        self.assertEqual(j.line_ids.outstanding,30)
        self.assertEqual(j.physical_status,'difference_detected')
        self.assertIn('cancelled_receipt_shortage',j.finding_ids.mapped('code'))

    def test_p2_17_cancelled_dispatch_backorder(self):
        p = self.picking(self.wa.lot_stock_id,self.company_transit)
        r = self.picking(self.company_transit,self.w2.lot_stock_id,80,origins=p.move_ids,picking_type=self.w2.int_type_id)
        self.complete(p,80)
        p.backorder_ids.action_cancel()
        self.complete(r,80)
        j = self.sync(p)
        self.assertEqual(j.line_ids.gross_dispatched,80)
        self.assertEqual(j.physical_status,'matched')

    def test_native_dispatch_and_receipt_returns(self):
        p = self.picking(self.wa.lot_stock_id,self.company_transit)
        r = self.picking(self.company_transit,self.w2.lot_stock_id,90,origins=p.move_ids,picking_type=self.w2.int_type_id)
        self.complete(p,100)
        self.complete(r,90)
        dispatch_return = p._create_return()
        dispatch_return.move_ids.product_uom_qty = 10
        dispatch_return.action_confirm()
        self.complete(dispatch_return,10)
        j = self.sync(p)
        self.assertEqual(j.line_ids.net_dispatched,90)
        self.assertEqual(j.physical_status,'matched')
        receipt_return = r._create_return()
        receipt_return.move_ids.product_uom_qty = 5
        receipt_return.action_confirm()
        self.complete(receipt_return,5)
        j.action_refresh()
        self.assertEqual(j.line_ids.net_received,85)
        self.assertEqual(j.line_ids.outstanding,5)
