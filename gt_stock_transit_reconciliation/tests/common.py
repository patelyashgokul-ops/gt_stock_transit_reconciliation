from odoo.tests.common import TransactionCase, new_test_user

class TransitCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Test identities never send signup/reset messages to external mail systems.
        cls.env = cls.env(context=dict(cls.env.context, no_reset_password=True, mail_notify_force_send=False))
        if getattr(cls, 'isolated_company', False):
            cls.a = cls.env['res.company'].create({'name': 'Isolated transit test company'})
            cls.env = cls.a.with_context(allowed_company_ids=cls.a.ids).with_company(cls.a).env
        else:
            cls.a = cls.env.company
        cls.b = cls.env['res.company'].create({'name':'Transit B'})
        cls.wa = cls.env['stock.warehouse'].search([('company_id','=',cls.a.id)],limit=1)
        if not cls.wa:
            cls.wa = cls.env['stock.warehouse'].create({'name': 'Isolated source warehouse', 'code': 'TA1', 'company_id': cls.a.id})
        cls.w2 = cls.env['stock.warehouse'].create({'name':'A2','code':'TA2','company_id':cls.a.id})
        cls.location = cls.env['stock.location'].create({'name':'Shared transit','usage':'transit','company_id':False})
        cls.company_transit = cls.env['stock.location'].create({'name':'Company A Transit','usage':'transit','company_id':cls.a.id})
        cls.company_b_transit = cls.env['stock.location'].create({'name':'Company B Transit','usage':'transit','company_id':cls.b.id})
        cls.multi_user = new_test_user(cls.env,login='transit_multi',groups='gt_stock_transit_reconciliation.group_user',company_id=cls.a.id,company_ids=[(6,0,[cls.a.id,cls.b.id])])
        cls.user = new_test_user(cls.env,login='transit_user',groups='gt_stock_transit_reconciliation.group_user',company_id=cls.a.id,company_ids=[(6,0,[cls.a.id])])
        cls.manager = new_test_user(cls.env,login='transit_manager',groups='gt_stock_transit_reconciliation.group_manager',company_id=cls.a.id,company_ids=[(6,0,[cls.a.id])])
        cls.outsider = new_test_user(cls.env,login='transit_outsider',groups='base.group_user',company_id=cls.a.id,company_ids=[(6,0,[cls.a.id])])
        cls.vals = dict(name='A-001',identity_key='chain-a',company_id=cls.a.id,source_warehouse_id=cls.wa.id,destination_warehouse_id=cls.w2.id,transit_location_id=cls.location.id)
        cls.journey = cls.env['gt.transit.reconciliation'].sudo().create(cls.vals)

        cls.product = cls.env['product.product'].create({'name':'Transit product','is_storable':True})
        cls.lot_product = cls.env['product.product'].create({'name':'Transit lot product','is_storable':True,'tracking':'lot'})
        cls.serial_product = cls.env['product.product'].create({'name':'Transit serial product','is_storable':True,'tracking':'serial'})
        cls.pack_uom = cls.env['uom.uom'].create({'name':'Transit pack six','relative_uom_id':cls.product.uom_id.id,'relative_factor':6})

    def completed_move(self, product, source, destination, quantity=1, lot=None, company=None):
        move=self.env['stock.move'].create({'company_id':(company or self.a).id,'product_id':product.id,'uom_id':product.uom_id.id,'product_uom_qty':quantity,'location_id':source.id,'location_dest_id':destination.id})
        move._action_confirm()
        self.env['stock.move.line'].create({'move_id':move.id,'company_id':(company or self.a).id,'product_id':product.id,'uom_id':product.uom_id.id,'quantity':quantity,'location_id':source.id,'location_dest_id':destination.id,'lot_id':lot.id if lot else False})
        move.picked=True
        move._action_done()
        return move

    def dispatch_and_receipt(self, product=None, quantity=2, lot=None):
        product = product or self.product
        self.env['stock.quant']._update_available_quantity(product, self.wa.lot_stock_id, quantity, lot_id=lot)
        dispatch = self.completed_move(product, self.wa.lot_stock_id, self.company_transit, quantity, lot)
        receipt = self.completed_move(product, self.company_transit, self.w2.lot_stock_id, quantity, lot)
        receipt.move_orig_ids = dispatch
        return dispatch, receipt
