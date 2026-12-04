from odoo.exceptions import ValidationError
from .common import TransitCase

class TestFoundation(TransitCase):
    def test_models_acl(self):
        for name in ['reconciliation','reconciliation.line','move.link','discrepancy','reason','route.policy','audit']:
            model='gt.transit.'+name
            self.assertIn(model,self.env.registry)
            self.assertTrue(self.env['ir.model.access'].search_count([('model_id.model','=',model)]))

    def test_invalid_routes(self):
        for change in [dict(destination_warehouse_id=self.wa.id),dict(transit_location_id=self.wa.lot_stock_id.id)]:
            with self.assertRaises(ValidationError),self.cr.savepoint():
                self.env['gt.transit.reconciliation'].sudo().create(dict(self.vals, **dict(change, name='bad',identity_key='bad')))
