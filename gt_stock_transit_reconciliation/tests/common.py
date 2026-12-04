from odoo.tests.common import TransactionCase, new_test_user

class TransitCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.a = cls.env.company
        cls.b = cls.env['res.company'].create({'name':'Transit B'})
        cls.wa = cls.env['stock.warehouse'].search([('company_id','=',cls.a.id)],limit=1)
        cls.w2 = cls.env['stock.warehouse'].create({'name':'A2','code':'TA2','company_id':cls.a.id})
        cls.location = cls.env['stock.location'].create({'name':'Shared transit','usage':'transit','company_id':False})
        cls.user = new_test_user(cls.env,login='transit_user',groups='gt_stock_transit_reconciliation.group_user',company_id=cls.a.id,company_ids=[(6,0,[cls.a.id])])
        cls.manager = new_test_user(cls.env,login='transit_manager',groups='gt_stock_transit_reconciliation.group_manager',company_id=cls.a.id,company_ids=[(6,0,[cls.a.id])])
        cls.outsider = new_test_user(cls.env,login='transit_outsider',groups='base.group_user',company_id=cls.a.id,company_ids=[(6,0,[cls.a.id])])
        cls.vals = dict(name='A-001',identity_key='chain-a',company_id=cls.a.id,source_warehouse_id=cls.wa.id,destination_warehouse_id=cls.w2.id,transit_location_id=cls.location.id)
        cls.journey = cls.env['gt.transit.reconciliation'].sudo().create(cls.vals)

        cls.product = cls.env['product.product'].create({'name':'Transit product','is_storable':True})
        cls.lot_product = cls.env['product.product'].create({'name':'Transit lot product','is_storable':True,'tracking':'lot'})
        cls.serial_product = cls.env['product.product'].create({'name':'Transit serial product','is_storable':True,'tracking':'serial'})
        cls.pack_uom = cls.env['uom.uom'].create({'name':'Transit pack six','relative_uom_id':cls.product.uom_id.id,'relative_factor':6})

    def completed_move(self, product, source, destination, quantity=1, lot=None):
        move=self.env['stock.move'].create({'company_id':self.a.id,'product_id':product.id,'uom_id':product.uom_id.id,'product_uom_qty':quantity,'location_id':source.id,'location_dest_id':destination.id})
        move._action_confirm()
        self.env['stock.move.line'].create({'move_id':move.id,'company_id':self.a.id,'product_id':product.id,'uom_id':product.uom_id.id,'quantity':quantity,'location_id':source.id,'location_dest_id':destination.id,'lot_id':lot.id if lot else False})
        move.picked=True
        move._action_done()
        return move
