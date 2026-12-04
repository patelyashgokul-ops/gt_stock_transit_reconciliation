from odoo.exceptions import AccessError
from .common import TransitCase

class TestCompanyIsolation(TransitCase):
    def test_company_rule(self):
        w1=self.env['stock.warehouse'].create({'name':'B1','code':'TB1','company_id':self.b.id})
        w2=self.env['stock.warehouse'].create({'name':'B2','code':'TB2','company_id':self.b.id})
        vals=dict(self.vals,company_id=self.b.id,source_warehouse_id=w1.id,destination_warehouse_id=w2.id)
        journey=self.env['gt.transit.reconciliation'].sudo().create(vals)
        for user in [self.user,self.manager]:
            with self.assertRaises(AccessError):
                journey.with_user(user).read(['name'])
