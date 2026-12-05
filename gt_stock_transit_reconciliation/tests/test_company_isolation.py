from odoo.exceptions import AccessError
from .common import TransitCase

class TestCompanyIsolation(TransitCase):
    def test_release_global_reasons_are_not_company_manager_configuration(self):
        reason = self.env.ref('gt_stock_transit_reconciliation.reason_0')
        self.assertFalse(reason.company_id)
        with self.assertRaises(AccessError):
            reason.with_user(self.manager).write({'evidence_required': not reason.evidence_required})
        model = self.env['gt.transit.reason'].with_user(self.manager)
        own = model.create({'name': 'Company-owned review policy', 'code': 'RELEASE_COMPANY_REASON'})
        self.assertEqual(own.company_id, self.a)
        own.write({'evidence_required': True})
        with self.assertRaises(AccessError):
            model.create({'name': 'Forbidden global policy', 'code': 'RELEASE_GLOBAL_REASON', 'company_id': False})
        with self.assertRaises(AccessError):
            model.create({'name': 'Forbidden foreign policy', 'code': 'RELEASE_FOREIGN_REASON', 'company_id': self.b.id})
        with self.assertRaises(AccessError):
            model.with_context(default_company_id=self.b.id).create({'name': 'Forbidden default company', 'code': 'RELEASE_CONTEXT_REASON'})

    def test_company_rule(self):
        w1=self.env['stock.warehouse'].create({'name':'B1','code':'TB1','company_id':self.b.id})
        w2=self.env['stock.warehouse'].create({'name':'B2','code':'TB2','company_id':self.b.id})
        vals=dict(self.vals,company_id=self.b.id,source_warehouse_id=w1.id,destination_warehouse_id=w2.id)
        journey=self.env['gt.transit.reconciliation'].sudo().create(vals)
        for user in [self.user,self.manager]:
            with self.assertRaises(AccessError):
                journey.with_user(user).read(['name'])

        line=self.env['gt.transit.reconciliation.line'].sudo().create({'reconciliation_id':journey.id,'product_id':self.product.id,'uom_id':self.product.uom_id.id})
        case=self.env['gt.transit.discrepancy'].create({'reconciliation_id':journey.id,'discrepancy_type':'other'})
        for record in [line,case]:
            with self.assertRaises(AccessError):
                record.with_user(self.user).read(['company_id'])

    def test_company_security_matrix(self):
        w1 = self.env['stock.warehouse'].create({'name':'Matrix B1','code':'MB1','company_id':self.b.id})
        w2 = self.env['stock.warehouse'].create({'name':'Matrix B2','code':'MB2','company_id':self.b.id})
        journey = self.env['gt.transit.reconciliation'].sudo().create(dict(
            self.vals, company_id=self.b.id, source_warehouse_id=w1.id,
            destination_warehouse_id=w2.id, name='B-MATRIX', identity_key='b-matrix'))
        line = self.env['gt.transit.reconciliation.line'].sudo().create({
            'reconciliation_id':journey.id,'product_id':self.product.id,'uom_id':self.product.uom_id.id})
        move = self.completed_move(self.product, w1.lot_stock_id, self.company_b_transit, company=self.b)
        link = self.env['gt.transit.move.link'].sudo().create({
            'reconciliation_id':journey.id,'line_id':line.id,'move_id':move.id,
            'move_line_id':move.move_line_ids.id,'source_uom_id':self.product.uom_id.id,
            'normalized_quantity':1,'contribution_type':'dispatch','attribution_method':'chain',
            'movement_at':move.date,'source_revision':'matrix','allocation_key':'matrix'})
        case = self.env['gt.transit.discrepancy'].create({'reconciliation_id':journey.id,'discrepancy_type':'other'})
        audit = self.env['gt.transit.audit'].sudo().create({'reconciliation_id':journey.id,'event_type':'matrix','actor_id':self.env.uid})
        reason = self.env['gt.transit.reason'].create({'name':'B only','code':'B_ONLY','company_id':self.b.id})
        policy = self.env['gt.transit.route.policy'].create({'name':'B route','company_id':self.b.id,
            'source_warehouse_id':w1.id,'destination_warehouse_id':w2.id,
            'transit_location_id':self.company_b_transit.id,'duration_hours':4})
        attachment = self.env['ir.attachment'].create({'name':'B evidence','raw':b'private',
            'res_model':case._name,'res_id':case.id})
        message = case.message_post(body='B private evidence')
        activity = self.env['mail.activity'].create({'res_model_id':self.env['ir.model']._get_id(case._name),
            'res_id':case.id,'activity_type_id':self.env.ref('mail.mail_activity_data_todo').id,
            'user_id':self.env.uid,'summary':'B private activity'})
        records = [journey,line,link,case,audit,reason,policy]
        for user in [self.user,self.manager]:
            for record in records:
                with self.assertRaises(AccessError):
                    record.with_user(user).read(['company_id'])
                self.assertFalse(self.env[record._name].with_user(user).search([('id','=',record.id)]))
            for record, field in [(attachment,'raw'), (message,'body'), (activity,'summary')]:
                with self.assertRaises(AccessError):
                    record.with_user(user).read([field])
            with self.assertRaises(AccessError):
                case.with_user(user).message_post(body='forged')
            with self.assertRaises(AccessError):
                case.with_user(user).write({'description':'cross-company write'})
            with self.assertRaises(AccessError):
                self.env['gt.transit.discrepancy'].with_user(user).create({'reconciliation_id':journey.id,'discrepancy_type':'other'})
            with self.assertRaises(AccessError):
                journey.with_user(user).with_context(allowed_company_ids=[self.b.id]).read(['name'])
        for record in records:
            self.assertTrue(record.with_user(self.multi_user).with_context(allowed_company_ids=[self.a.id,self.b.id]).read(['company_id']))
            with self.assertRaises(AccessError):
                record.with_user(self.multi_user).with_context(allowed_company_ids=[self.a.id]).read(['company_id'])
        with self.assertRaises(AccessError):
            self.env['gt.transit.audit'].with_user(self.manager)._record_event(journey.with_user(self.manager),'bad','bad')
        with self.assertRaises(AccessError):
            self.env['gt.transit.audit'].with_user(self.user)._record_event(self.journey.with_user(self.user),'bad','bad')
