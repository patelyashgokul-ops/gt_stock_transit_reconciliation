from odoo.exceptions import AccessError
from .common import TransitCase

class TestSecurity(TransitCase):
    def test_protection(self):
        for user in [self.user,self.manager]:
            with self.assertRaises(AccessError):
                self.journey.with_user(user).with_context(bypass_security=True,transit_internal=True).write({'physical_status':'matched'})
            with self.assertRaises(AccessError):
                self.env['gt.transit.audit'].with_user(user).create({'event_type':'fake'})
            with self.assertRaises(AccessError):
                self.journey.with_user(user).unlink()

    def test_outsider(self):
        with self.assertRaises(AccessError):
            self.journey.with_user(self.outsider).read(['name'])

    def test_case_metadata(self):
        case=self.env['gt.transit.discrepancy'].with_user(self.user).create({'reconciliation_id':self.journey.id,'discrepancy_type':'other'})
        case.write({'description':'Evidence'})
        for vals in [{'status':'resolved'},{'reviewer_id':self.user.id},{'review_notes':'approved'}]:
            with self.assertRaises(AccessError):
                case.write(vals)

    def test_audit_append_only(self):
        event=self.env['gt.transit.audit'].with_user(self.manager)._record_event(self.journey.with_user(self.manager),'test','Actor preserved')
        self.assertEqual(event.actor_id,self.manager)
        for user in [self.user,self.manager]:
            with self.assertRaises(AccessError):
                event.with_user(user).write({'description':'forged'})
            with self.assertRaises(AccessError):
                event.with_user(user).unlink()

    def test_attachments_and_chatter(self):
        attachment=self.env['ir.attachment'].sudo().create({'name':'private.txt','raw':b'hello','res_model':self.journey._name,'res_id':self.journey.id})
        with self.assertRaises(AccessError):
            attachment.with_user(self.outsider).read(['raw'])
        with self.assertRaises(AccessError):
            self.journey.with_user(self.outsider).message_post(body='Unauthorized')

    def test_user_cannot_create_source_models(self):
        for name in ['reconciliation','reconciliation.line','move.link']:
            for user in [self.user,self.manager]:
                with self.assertRaises(AccessError):
                    self.env['gt.transit.'+name].with_user(user).with_context(internal=True,skip_security=True).create({})

    def test_restricted_activity(self):
        activity=self.env['mail.activity'].sudo().create({'res_model_id':self.env['ir.model']._get_id(self.journey._name),'res_id':self.journey.id,'activity_type_id':self.env.ref('mail.mail_activity_data_todo').id,'user_id':self.manager.id,'summary':'Private investigation'})
        with self.assertRaises(AccessError):
            activity.with_user(self.outsider).read(['summary'])

    def test_no_financial_fields_or_stock_manager(self):
        for user in [self.user,self.manager]:
            self.assertFalse(user.has_group('stock.group_stock_manager'))
        fields=self.env['gt.transit.reconciliation'].with_user(self.user).fields_get()
        self.assertFalse(set(fields) & {'standard_price','estimated_exposure','cost_basis'})

    def test_context_default_review_metadata(self):
        case = self.env['gt.transit.discrepancy'].with_user(self.user).with_context(
            default_status='resolved', default_reviewer_id=self.user.id,
            default_review_notes='forged', default_reviewed_at='2026-01-01 00:00:00',
        ).create({'reconciliation_id': self.journey.id, 'discrepancy_type': 'other'})
        self.assertEqual(case.status, 'open')
        self.assertFalse(case.reviewer_id)
        self.assertFalse(case.reviewed_at)
        self.assertFalse(case.review_notes)

    def test_import_and_rpc_guards(self):
        from odoo.service.model import call_kw
        from odoo.exceptions import UserError
        for user in [self.user, self.manager]:
            model = self.env['gt.transit.reconciliation'].with_user(user)
            with self.assertRaises(AccessError):
                call_kw(model, 'write', [[self.journey.id], {'physical_status':'matched'}],
                        {'context': {'bypass_security':True, 'allowed_company_ids':[self.a.id]}})
            with self.assertRaises((AccessError, UserError)):
                call_kw(self.env['gt.transit.audit'].with_user(user), '_record_event', [], {})
            result = model.load(['.id', 'physical_status'], [[str(self.journey.id), 'matched']])
            self.assertTrue(result['messages'])
            self.assertEqual(self.journey.physical_status, 'pending_dispatch')
        case = self.env['gt.transit.discrepancy'].with_user(self.user).create(
            {'reconciliation_id':self.journey.id, 'discrepancy_type':'other'})
        with self.assertRaises(AccessError):
            call_kw(case, 'write', [[case.id], {'status':'resolved'}], {})
