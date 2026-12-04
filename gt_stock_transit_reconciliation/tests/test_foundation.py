from odoo.exceptions import ValidationError
from psycopg2 import IntegrityError
from .common import TransitCase

class TestFoundation(TransitCase):
    def test_models_acl(self):
        for name in ['reconciliation','reconciliation.line','move.link','discrepancy','reason','route.policy','audit']:
            model='gt.transit.'+name
            self.assertIn(model,self.env.registry)
            self.assertTrue(self.env['ir.access'].search_count([('model_id.model','=',model)]))

    def test_invalid_routes(self):
        for change in [dict(destination_warehouse_id=self.wa.id),dict(transit_location_id=self.wa.lot_stock_id.id)]:
            with self.assertRaises(ValidationError),self.cr.savepoint():
                self.env['gt.transit.reconciliation'].sudo().create(dict(self.vals, **dict(change, name='bad',identity_key='bad')))

    def test_policy_duration_and_duplicates(self):
        vals=dict(name='Policy',company_id=self.a.id,source_warehouse_id=self.wa.id,destination_warehouse_id=self.w2.id,transit_location_id=self.location.id,duration_hours=4,warning_hours=1)
        policy=self.env['gt.transit.route.policy'].with_user(self.manager).create(vals)
        with self.assertRaises(IntegrityError),self.cr.savepoint():
            policy.write({'duration_hours':0})
        with self.assertRaises((ValidationError,IntegrityError)),self.cr.savepoint():
            self.env['gt.transit.route.policy'].with_user(self.manager).create(vals)

    def test_line_identity_and_formula(self):
        vals=dict(reconciliation_id=self.journey.id,product_id=self.product.id,uom_id=self.product.uom_id.id,gross_dispatched=6,gross_received=2)
        line=self.env['gt.transit.reconciliation.line'].sudo().create(vals)
        self.assertEqual(line.outstanding,4)
        self.assertEqual(line.excess,0)
        self.assertEqual(self.pack_uom._compute_quantity(2,self.product.uom_id,round=False),12)
        with self.assertRaises(ValidationError),self.cr.savepoint():
            line.write({'uom_id':self.pack_uom.id})
        with self.assertRaises(ValidationError),self.cr.savepoint():
            line.write({'dispatch_reversals':7})

    def test_source_allocation(self):
        move=self.completed_move(self.product,self.wa.lot_stock_id,self.location,quantity=3)
        self.assertEqual(move.state,'done')
        line=self.env['gt.transit.reconciliation.line'].sudo().create(dict(reconciliation_id=self.journey.id,product_id=self.product.id,uom_id=self.product.uom_id.id))
        vals=dict(reconciliation_id=self.journey.id,line_id=line.id,move_id=move.id,move_line_id=move.move_line_ids.id,source_uom_id=self.product.uom_id.id,normalized_quantity=2,contribution_type='dispatch',attribution_method='chain',movement_at=move.date,source_revision='fixture',allocation_key='first')
        self.env['gt.transit.move.link'].sudo().create(vals)
        with self.assertRaises(ValidationError),self.cr.savepoint():
            self.env['gt.transit.move.link'].sudo().create(dict(vals,allocation_key='second'))
        split = self.env['gt.transit.move.link'].sudo().create(dict(vals,allocation_key='valid-split',normalized_quantity=1))
        self.assertEqual(split.normalized_quantity,1)

    def test_cross_company_route_and_source(self):
        w=self.env['stock.warehouse'].create({'name':'Other company warehouse','code':'TCB','company_id':self.b.id})
        with self.assertRaises(ValidationError),self.cr.savepoint():
            self.env['gt.transit.reconciliation'].sudo().create(dict(self.vals,name='bad-b',identity_key='bad-b',destination_warehouse_id=w.id))
        move=self.completed_move(self.product,self.wa.lot_stock_id,self.location)
        line=self.env['gt.transit.reconciliation.line'].sudo().create({'reconciliation_id':self.journey.id,'product_id':self.product.id,'uom_id':self.product.uom_id.id})
        wrong=self.env['stock.move'].create({'company_id':self.b.id,'product_id':self.product.id,'uom_id':self.product.uom_id.id,'product_uom_qty':1,'location_id':w.lot_stock_id.id,'location_dest_id':self.location.id})
        with self.assertRaises(ValidationError),self.cr.savepoint():
            self.env['gt.transit.move.link'].sudo().create({'reconciliation_id':self.journey.id,'line_id':line.id,'move_id':wrong.id,'move_line_id':move.move_line_ids.id,'source_uom_id':self.product.uom_id.id,'normalized_quantity':1,'contribution_type':'dispatch','attribution_method':'chain','movement_at':move.date,'source_revision':'wrong','allocation_key':'wrong'})

    def test_lot_and_serial_identity(self):
        lot=self.env['stock.lot'].create({'name':'LOT1','product_id':self.lot_product.id,'company_id':self.a.id})
        with self.assertRaises(ValidationError),self.cr.savepoint():
            self.env['gt.transit.reconciliation.line'].sudo().create({'reconciliation_id':self.journey.id,'product_id':self.product.id,'uom_id':self.product.uom_id.id,'lot_id':lot.id})
        with self.assertRaises(ValidationError),self.cr.savepoint():
            self.env['gt.transit.reconciliation.line'].sudo().create({'reconciliation_id':self.journey.id,'product_id':self.serial_product.id,'uom_id':self.serial_product.uom_id.id,'matching_status':'matched','ambiguous':False})

    def test_install_no_business_movements(self):
        # Updates must preserve legitimate stock and reconciliation records.
        # Fresh database zero-row assertions are executed by the installation
        # verification script; a reusable upgrade regression checks that this
        # addon ships no business-record data of its own.
        self.assertFalse(self.env['ir.model.data'].sudo().search_count([
            ('module', '=', 'gt_stock_transit_reconciliation'),
            ('model', 'in', ['stock.move', 'stock.move.line', 'stock.quant', 'account.move',
                            'gt.transit.reconciliation', 'gt.transit.move.link'])]))

    def test_tracked_dispatch_receipt_fixtures(self):
        for product in [self.product, self.lot_product, self.serial_product]:
            lot = self.env['stock.lot'].create({'name':'TRACK-'+str(product.id), 'product_id':product.id,'company_id':self.a.id}) if product.tracking != 'none' else None
            dispatch, receipt = self.dispatch_and_receipt(product, quantity=1, lot=lot)
            self.assertEqual(dispatch.state, 'done')
            self.assertEqual(receipt.state, 'done')
            self.assertEqual(receipt.move_orig_ids, dispatch)
            self.assertEqual(receipt.move_line_ids.lot_id, lot or self.env['stock.lot'])
