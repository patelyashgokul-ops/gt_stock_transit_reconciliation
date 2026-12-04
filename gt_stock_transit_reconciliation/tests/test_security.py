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
