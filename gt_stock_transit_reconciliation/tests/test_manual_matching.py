from odoo.exceptions import AccessError, ValidationError
from .test_reconciliation_engine import TestReconciliationEngine


class TestManualMatching(TestReconciliationEngine):
    # Reuse the Phase 1 fixtures and engine helpers, without inheriting tests.
    def unmatched(self, product=None, dispatch_lot=None, receipt_lot=None):
        d, r = self.pair(10 if not product else 1, 10 if not product else 1, product, dispatch_lot, receipt_lot)
        r.move_orig_ids = False
        self.env['gt.transit.route.policy'].create({'name':'Reviewed route', 'company_id':self.a.id,
            'source_warehouse_id':self.wa.id, 'destination_warehouse_id':self.w2.id,
            'transit_location_id':self.company_transit.id, 'duration_hours':4})
        return self.sync(d), r

    def wizard(self, journey, receipt, qty=10):
        return self.env['gt.transit.match.wizard'].with_user(self.manager).create({
            'reconciliation_id':journey.id, 'move_line_id':receipt.move_line_ids.id,
            'quantity':qty, 'justification':'Carrier receipt and dispatch documents reviewed.'})

    def test_p2_36_43_manual_matching_preserved(self):
        j, r = self.unmatched()
        w = self.wizard(j,r)
        w.action_preview()
        w.action_confirm()
        self.assertEqual(j.physical_status, 'matched')
        manual = j.move_link_ids.filtered(lambda l:l.attribution_method == 'manual')
        self.assertEqual(manual.acting_manager_id,self.manager)
        revision = j.source_revision
        j.action_refresh()
        self.assertEqual(j.source_revision, revision)
        self.assertEqual(j.move_link_ids.filtered(lambda l:l.attribution_method == 'manual'), manual)

    def test_p2_37_unauthorized_matching(self):
        j, r = self.unmatched()
        with self.assertRaises(AccessError):
            self.env['gt.transit.match.wizard'].with_user(self.user).create({
                'reconciliation_id':j.id, 'move_line_id':r.move_line_ids.id, 'quantity':10,'justification':'RPC'})
        w = self.wizard(j,r)
        with self.assertRaises(AccessError):
            w.with_user(self.user).action_confirm()
        with self.assertRaises(AccessError):
            w.write({'preview_revision':'forged'})

    def test_p2_38_excessive_manual_allocation(self):
        j, r = self.unmatched()
        with self.assertRaises(ValidationError):
            self.wizard(j,r,11).action_preview()

    def test_p2_39_stale_preview(self):
        j, r = self.unmatched()
        w = self.wizard(j,r)
        w.action_preview()
        w.quantity = 9
        with self.assertRaises(ValidationError):
            w.action_confirm()
        self.assertFalse(j.move_link_ids.filtered(lambda l:l.attribution_method == 'manual'))

    def test_p2_40_manual_preserves_serial(self):
        lots = self.env['stock.lot'].create([{'name':n,'product_id':self.serial_product.id,'company_id':self.a.id} for n in ['MAN-SN1','MAN-SN2']])
        j, r = self.unmatched(self.serial_product,lots[0],lots[1])
        w = self.wizard(j,r,1)
        w.action_preview()
        w.action_confirm()
        self.assertEqual(j.physical_status,'difference_detected')
        self.assertEqual(j.move_link_ids.filtered(lambda l:l.attribution_method == 'manual').lot_id,lots[1])

    def test_p2_51_manual_history_and_revocation(self):
        j, r = self.unmatched()
        w = self.wizard(j,r)
        w.action_preview()
        w.action_confirm()
        manual = j.move_link_ids.filtered(lambda l:l.attribution_method == 'manual')
        # A new proven dispatch anchor feeds the previously reviewed receipt.
        other = self.completed_move(self.product,self.wa.lot_stock_id,self.company_transit,10)
        r.move_orig_ids = other
        j.action_refresh()
        self.assertEqual(j.physical_status,'unmatched')
        self.assertTrue(manual.active)
        self.assertIn('manual_conflict',j.finding_ids.mapped('code'))
        revoke = self.wizard(j,r)
        revoke.revoke_link_id = manual
        revoke.justification = 'Correcting historical attribution after new source evidence.'
        revoke.action_preview()
        revoke.action_confirm()
        self.assertFalse(manual.active)
        self.assertTrue(manual.revoked_at)
        self.assertTrue(manual.revocation_reason)


# Inherit helpers only. Imported TestCase classes are not registered in this module.
for _name in list(TestReconciliationEngine.__dict__):
    if _name.startswith('test_'):
        setattr(TestManualMatching, _name, None)
