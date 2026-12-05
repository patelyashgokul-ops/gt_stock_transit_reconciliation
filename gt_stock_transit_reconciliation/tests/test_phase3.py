from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests.common import new_test_user
from psycopg2 import IntegrityError

from .common import TransitCase
from ..models.aging import bucket, elapsed, deadline_status


class TestPhase3(TransitCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.reviewer = new_test_user(cls.env, login='p3_reviewer', groups='gt_stock_transit_reconciliation.group_manager',
            company_id=cls.a.id, company_ids=[(6, 0, [cls.a.id])])
        cls.policy = cls.env['gt.transit.route.policy'].with_user(cls.manager).create({
            'name': '48 elapsed hours', 'company_id': cls.a.id, 'source_warehouse_id': cls.wa.id,
            'destination_warehouse_id': cls.w2.id, 'transit_location_id': cls.company_transit.id,
            'duration_hours': 48, 'warning_hours': 12, 'responsible_id': cls.user.id})
        cls.reason = cls.env['gt.transit.reason'].with_user(cls.manager).create({
            'name': 'Investigated difference', 'code': 'P3_REASON', 'evidence_required': True})

    def sync(self, move):
        return self.env['gt.transit.engine'].with_user(self.manager)._sync_moves(move.with_user(self.manager))

    def route(self, quantity=10, received=0):
        dispatch = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, quantity)
        receipt = self.env['stock.move'].create({'company_id': self.a.id, 'product_id': self.product.id,
            'uom_id': self.product.uom_id.id, 'product_uom_qty': quantity, 'location_id': self.company_transit.id,
            'location_dest_id': self.w2.lot_stock_id.id, 'move_orig_ids': [(6, 0, dispatch.ids)]})
        receipt._action_confirm(merge=False)
        if received:
            self.env['stock.move.line'].create({'move_id': receipt.id, 'company_id': self.a.id,
                'product_id': self.product.id, 'uom_id': self.product.uom_id.id, 'quantity': received,
                'location_id': self.company_transit.id, 'location_dest_id': self.w2.lot_stock_id.id})
            receipt.picked = True
            receipt._action_done()
        journey = self.sync(dispatch)
        return journey, dispatch, receipt

    def case(self, journey=None, kind='shortage', quantity=10):
        journey = journey or self.route()[0]
        return self.env['gt.transit.discrepancy'].with_user(self.manager).create({
            'reconciliation_id': journey.id, 'line_id': journey.line_ids[:1].id, 'discrepancy_type': kind,
            'quantity': quantity, 'uom_id': self.product.uom_id.id, 'responsible_id': self.user.id,
            'description': 'Carrier and warehouse investigation.'})

    def evidence(self, case):
        attachment = self.env['ir.attachment'].with_user(self.user).create({'name': 'carrier.txt', 'raw': b'Carrier signed report',
            'res_model': case._name, 'res_id': case.id})
        return self.env['gt.transit.evidence'].with_user(self.user).create({'case_id': case.id,
            'attachment_id': attachment.id, 'category': 'transport', 'description': 'Signed carrier report'})

    def prepare(self, case=None, quantity=10, resolution='confirmed_loss'):
        case = (case or self.case()).with_user(self.user)
        case.action_start_investigation()
        self.evidence(case)
        case.write({'reason_id': self.reason.id, 'root_cause': 'Carrier confirms the affected units.',
            'resolution_type': resolution, 'proposed_quantity': quantity, 'proposed_resolution': 'Administrative decision; no stock correction.'})
        return case

    def test_p3_01_04_route_validation(self):
        self.assertEqual(self.policy.duration_hours, 48)
        days = self.policy.copy({'transit_location_id': self.location.id, 'duration_unit': 'days', 'duration_display': 2})
        self.assertEqual(days.duration_hours, 48)
        for vals in [{'duration_hours': 0}, {'duration_hours': -1}, {'warning_hours': -1}, {'warning_hours': 49}]:
            with self.assertRaises((IntegrityError, ValidationError)), self.cr.savepoint():
                self.policy.write(vals)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.policy.write({'company_id': self.b.id})
        for vals in [{'company_id': self.b.id}, {'code': 'REPLACED_IDENTITY'}]:
            with self.assertRaises(ValidationError):
                self.reason.write(vals)

    def test_p3_05_06_missing_conflicting_policy(self):
        journey, _, _ = self.route()
        self.policy.active = False
        # Existing commitments survive archival. A new dispatch receives no guessed deadline.
        new = self.route()[0]
        self.assertFalse(new.expected_arrival_at)
        self.assertEqual(new.deadline_status, 'no_policy')
        self.assertIn('Missing', new.aging_warning)
        with patch.object(type(journey), '_select_policy', return_value=self.policy | self.policy.copy({'active': False})):
            journey._refresh_aging()
        self.assertIn('Conflicting', journey.aging_warning)
        dispatch = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 10)
        self.env['stock.move'].create({'company_id': self.a.id, 'product_id': self.product.id,
            'uom_id': self.product.uom_id.id, 'product_uom_qty': 10, 'location_id': self.company_transit.id,
            'location_dest_id': self.w2.lot_stock_id.id, 'move_orig_ids': [(6, 0, dispatch.ids)]})._action_confirm(merge=False)
        historical_context = self.env['gt.transit.engine'].with_user(self.manager).with_context(active_test=False)
        current = historical_context._sync_moves(dispatch)
        self.assertFalse(current.expected_arrival_at)
        self.assertEqual(current.deadline_status, 'no_policy')

    def test_p3_07_08_actual_timestamp_snapshot(self):
        journey, dispatch, _ = self.route()
        snapshot = journey.policy_snapshot_ids
        self.assertEqual(snapshot.expected_at, dispatch.date + timedelta(hours=48))
        self.policy.duration_hours = 72
        journey.action_refresh()
        self.assertEqual(snapshot.duration_hours, 48)
        self.assertEqual(journey.expected_arrival_at, dispatch.date + timedelta(hours=48))

    def test_p3_09_10_deadline_revision(self):
        journey, dispatch, _ = self.route()
        journey._refresh_aging(dispatch.date + timedelta(hours=49))
        snapshot = journey.policy_snapshot_ids
        self.assertTrue(snapshot.ever_overdue)
        wizard = self.env['gt.transit.deadline.wizard'].with_user(self.manager).create({
            'reconciliation_id': journey.id, 'snapshot_id': snapshot.id,
            'expected_at': snapshot.expected_at + timedelta(hours=24), 'justification': 'Carrier operational route change.'})
        with self.assertRaises(AccessError):
            wizard.with_user(self.user).action_apply()
        old = snapshot.expected_at
        wizard.action_apply()
        self.assertTrue(snapshot.ever_overdue)
        audit = self.env['gt.transit.audit'].search([('reconciliation_id', '=', journey.id), ('event_type', '=', 'deadline_revision')])
        self.assertEqual(audit.previous_value, str(old))

    def test_p3_11_15_elapsed_boundaries(self):
        start = datetime(2026, 1, 1)
        self.assertEqual(elapsed(start, start + timedelta(hours=72)), 72)
        aware = start.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=5, minutes=30)))
        self.assertEqual(elapsed(aware, start + timedelta(hours=1)), 1)
        self.assertEqual(fields.Datetime.context_timestamp(self.journey.with_context(tz='Asia/Kolkata'), start).utcoffset(),
                         timedelta(hours=5, minutes=30))
        for value, result in [(0, '0_3'), (71.999, '0_3'), (72, '3_8'), (192, '8_16'), (384, '16_31'), (744, '31_plus')]:
            self.assertEqual(bucket(value), result)
        end = start + timedelta(hours=48)
        for hours, result in [(35.999, 'within'), (36, 'approaching'), (48, 'approaching'), (48.001, 'overdue')]:
            self.assertEqual(deadline_status(start + timedelta(hours=hours), [end], 12), result)

    def test_p3_16_completed_clock_stops(self):
        journey, dispatch, receipt = self.route(received=10)
        journey._refresh_aging(receipt.date + timedelta(hours=100))
        duration = journey.actual_duration_hours
        journey._refresh_aging(receipt.date + timedelta(hours=200))
        self.assertEqual(journey.actual_duration_hours, duration)
        self.assertEqual(journey.completion_at, receipt.date)

    def test_p3_17_20_multiple_dispatch_uncertainty(self):
        journey, dispatch, _ = self.route()
        second = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 5)
        # Actual same backorder family simulated by a shared picking anchor is covered
        # in native Phase 2 tests; this test exercises the aging service's pooled inputs.
        line = journey.line_ids
        dispatch.date = dispatch.date - timedelta(days=2)
        link = journey.move_link_ids.filtered(lambda l: l.contribution_type == 'dispatch')
        link.sudo().write({'movement_at': dispatch.date})
        link.sudo().copy({'allocation_key': 'p3-second', 'move_id': second.id, 'move_line_id': second.move_line_ids.id,
                   'normalized_quantity': 5, 'movement_at': second.date}).sudo()
        line.sudo().write({'gross_dispatched': 15, 'gross_received': 10})
        journey._refresh_aging(second.date + timedelta(hours=49))
        self.assertEqual(journey.aging_confidence, 'uncertain')
        self.assertEqual(journey.aging_bucket, 'unknown')
        self.assertEqual(journey.deadline_status, 'possibly_overdue')
        self.assertFalse(any(journey.policy_snapshot_ids.mapped('ever_overdue')))
        self.assertGreater(journey.age_hours, journey.youngest_age_hours)
        journey._refresh_aging(dispatch.date - timedelta(hours=1))
        self.assertIn('Future', journey.aging_warning)
        self.assertGreaterEqual(journey.age_hours, 0)

    def test_p3_21_22_26_27_detection_identity(self):
        self.policy.auto_create_cases = True
        journey, dispatch, receipt = self.route()
        self.assertFalse(journey.discrepancy_ids)
        receipt._action_cancel()
        journey.action_refresh()
        cases = journey.discrepancy_ids
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases.discrepancy_type, 'shortage')
        self.assertEqual(cases.quantity, 10)
        before = (cases.ids, cases.case_revision, len(cases.activity_ids), self.env['gt.transit.audit'].search_count([('discrepancy_id', '=', cases.id)]))
        journey.action_refresh()
        self.assertEqual(before, (journey.discrepancy_ids.ids, cases.case_revision, len(cases.activity_ids), self.env['gt.transit.audit'].search_count([('discrepancy_id', '=', cases.id)])))

    def test_p3_28_32_assignment_and_transitions(self):
        case = self.case()
        self.assertEqual(case.status, 'open')
        with self.assertRaises(ValidationError), self.cr.savepoint():
            case.action_assign_investigator(self.outsider.id)
        with self.assertRaises(AccessError):
            case.with_user(self.user).write({'status': 'resolved'})
        with self.assertRaises(AccessError):
            case.with_user(self.user).write({'review_explanation': 'Forged reviewer notes', 'description': 'Mixed write'})
        with self.assertRaises(AccessError):
            case.with_user(self.user).read(['review_explanation'])
        with self.assertRaises(UserError):
            case.action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        case.with_user(self.user).action_start_investigation()
        self.assertEqual(case.status, 'investigating')
        with self.assertRaises(UserError):
            case.action_start_investigation()

    def test_p3_33_required_evidence(self):
        case = self.case().with_user(self.user)
        case.action_start_investigation()
        case.write({'reason_id': self.reason.id, 'root_cause': 'Unknown carton location', 'resolution_type': 'confirmed_loss',
                    'proposed_quantity': 10, 'proposed_resolution': 'Loss acknowledgment.'})
        with self.assertRaises(ValidationError):
            case.action_submit_resolution()
        self.assertFalse(case.proposal_ids)
        self.assertEqual(case.status, 'investigating')

    def test_release_dedicated_evidence_registration_authorization(self):
        case = self.prepare()
        action = case.action_register_evidence()
        self.assertEqual(action['res_model'], 'gt.transit.evidence')
        self.assertEqual(action['context'], {'default_case_id': case.id})
        with self.assertRaises(AccessError):
            case.with_user(self.outsider).action_register_evidence()
        with self.assertRaises(AccessError):
            case.with_context(allowed_company_ids=self.b.ids).action_register_evidence()
        case.action_submit_resolution()
        with self.assertRaises(UserError):
            case.action_register_evidence()

    def test_release_readonly_evidence_form_default_is_authorized(self):
        case = self.case().with_user(self.user)
        case.action_start_investigation()
        attachment = self.env['ir.attachment'].with_user(self.user).create({'name': 'readonly_form.txt', 'raw': b'Private form default fixture',
            'res_model': case._name, 'res_id': case.id})
        model = self.env['gt.transit.evidence'].with_user(self.user)
        evidence = model.with_context(default_case_id=case.id, default_uploaded_by=self.outsider.id).create({
            'attachment_id': attachment.id, 'description': 'Register through an authorized readonly case default.'})
        self.assertEqual(evidence.case_id, case)
        self.assertEqual(evidence.uploaded_by, self.user)
        with self.assertRaises(ValidationError):
            model.create({'attachment_id': attachment.id, 'description': 'Missing case is an actionable validation error.'})
        with self.assertRaises(AccessError):
            model.with_context(default_case_id=case.id, allowed_company_ids=self.b.ids).create({
                'attachment_id': attachment.id, 'description': 'A context cannot grant foreign company access.'})

    def test_p3_34_37_evidence_protection(self):
        case = self.prepare()
        evidence = case.evidence_ids
        foreign = self.env['ir.attachment'].sudo().create({'name': 'foreign', 'raw': b'private', 'res_model': 'res.company', 'res_id': self.b.id})
        with self.assertRaises((AccessError, ValidationError)), self.cr.savepoint():
            self.env['gt.transit.evidence'].with_user(self.user).create({'case_id': case.id, 'attachment_id': foreign.id, 'description': 'Invalid'})
        for vals in [{'raw': b'replaced'}, {'public': True}, {'res_id': 0}, {'access_token': 'public'}]:
            with self.assertRaises(AccessError):
                evidence.attachment_id.with_user(self.user).write(vals)
        case.action_submit_resolution()
        with self.assertRaises(UserError):
            evidence.action_supersede()
        with self.assertRaises(AccessError):
            evidence.write({'description': 'changed'})
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        with self.assertRaises(AccessError):
            evidence.attachment_id.unlink()

    def test_p3_38_43_independent_approval_and_rejection(self):
        case = self.prepare().with_user(self.manager)
        case.action_submit_resolution()
        with self.assertRaises(AccessError):
            case.with_user(self.user).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        with self.assertRaises(AccessError):
            case.action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        with self.assertRaises(ValidationError):
            case.with_user(self.reviewer)._review(False, '')
        case.with_user(self.reviewer)._review(False, 'Carrier evidence needs further validation.')
        self.assertEqual(case.status, 'rejected')
        rejected = case.current_proposal_id
        case.with_user(self.user).action_start_investigation()
        case.with_user(self.user).action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.assertEqual(rejected.decision, 'rejected')
        self.assertEqual(case.status, 'resolved')
        self.assertEqual(case.current_proposal_id.reviewed_by, self.reviewer)
        self.assertEqual(case.reconciliation_id.investigation_status, 'closed')

    def test_p3_44_stale_stock_blocks_approval(self):
        case = self.prepare()
        case.action_submit_resolution()
        source = case.reconciliation_id.source_move_ids[:1]
        source.date += timedelta(seconds=1)
        with self.assertRaises(UserError):
            case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.assertEqual(case.current_proposal_id.decision, 'pending')
        self.assertEqual(case.status, 'pending_approval')

    def test_p3_45_stale_evidence_blocks_approval(self):
        case = self.prepare()
        case.action_submit_resolution()
        # Simulates storage corruption outside supported ORM; users cannot do this.
        self.cr.execute('UPDATE gt_transit_evidence SET checksum=%s WHERE id=%s', ['corrupt', case.evidence_ids.id])
        case.evidence_ids.invalidate_recordset()
        with self.assertRaises(ValidationError):
            case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.assertFalse(case.reviewer_id)

    def test_p3_46_49_partial_resolution(self):
        case = self.prepare(quantity=4)
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.assertEqual(case.approved_quantity, 4)
        self.assertEqual(case.remaining_quantity, 6)
        self.assertEqual(case.actual_outstanding, 10)
        self.assertEqual(case.status, 'reopened')
        case.action_start_investigation()
        case.write({'proposed_quantity': 7})
        with self.assertRaises(ValidationError):
            case.action_submit_resolution()

    def test_p3_50_51_damage_does_not_deduct_receipts(self):
        journey = self.route(received=10)[0]
        vals = {'reconciliation_id': journey.id, 'line_id': journey.line_ids.id, 'discrepancy_type': 'damage',
                'quantity': 2, 'uom_id': self.product.uom_id.id, 'responsible_id': self.user.id,
                'description': 'Two crushed units received.', 'damage_location': 'destination', 'discovery_date': fields.Date.today()}
        first = self.env['gt.transit.discrepancy'].with_user(self.manager).create(vals)
        case = self.prepare(first, 2, 'confirmed_damage')
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.assertEqual(journey.line_ids.gross_received, 10)
        self.assertEqual(journey.line_ids.outstanding, 0)
        second = self.env['gt.transit.discrepancy'].with_user(self.manager).create(vals)
        self.assertTrue(second.damage_overlap)
        self.assertTrue(first.damage_overlap)
        lot = self.env['stock.lot'].create({'name': 'DAMAGED-SERIAL', 'product_id': self.serial_product.id, 'company_id': self.a.id})
        dispatch, _ = self.dispatch_and_receipt(self.serial_product, quantity=1, lot=lot)
        serial_journey = self.sync(dispatch)
        with self.assertRaises(ValidationError), self.cr.savepoint():
            self.env['gt.transit.discrepancy'].with_user(self.manager).create(dict(vals,
                reconciliation_id=serial_journey.id, line_id=serial_journey.line_ids.id, quantity=0.5,
                uom_id=self.serial_product.uom_id.id))

    def test_p3_52_56_late_receipt_reopens(self):
        journey, dispatch, _ = self.route()
        case = self.prepare(self.case(journey))
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        approved = case.current_proposal_id
        receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 10)
        receipt.move_orig_ids = dispatch
        journey.action_refresh()
        self.assertEqual(journey.line_ids.outstanding, 0)
        self.assertEqual(case.status, 'reopened')
        self.assertTrue(case.late_receipt_review)
        self.assertEqual(approved.decision, 'approved')
        count = self.env['gt.transit.audit'].search_count([('discrepancy_id', '=', case.id)])
        journey.action_refresh()
        self.assertEqual(self.env['gt.transit.audit'].search_count([('discrepancy_id', '=', case.id)]), count)

    def test_p3_55_unrelated_policy_change_does_not_reopen(self):
        case = self.prepare()
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        revision = case.reconciliation_id.source_revision
        self.policy.warning_hours = 5
        case.reconciliation_id.with_user(self.manager).action_refresh()
        self.assertEqual(case.status, 'resolved')
        self.assertEqual(case.reconciliation_id.source_revision, revision)

    def test_p3_57_60_activities_audit_actor(self):
        case = self.case()
        self.assertEqual(case.activity_ids.user_id, self.user)
        count = len(case.activity_ids)
        case.action_assign_investigator(self.user.id)
        self.assertEqual(len(case.activity_ids), count)
        case.with_user(self.user).action_start_investigation()
        event = self.env['gt.transit.audit'].search([('discrepancy_id', '=', case.id), ('event_type', '=', 'investigation_started')])
        self.assertEqual(event.actor_id, self.user)
        with self.assertRaises(AccessError):
            event.with_user(self.manager).write({'actor_id': self.manager.id})
        with self.assertRaises(AccessError):
            self.env['gt.transit.audit'].with_user(self.user).create({'event_type': 'fake'})

    def test_p3_61_62_case_chatter_activity_company_boundary(self):
        case = self.prepare()
        protected = [(case, ['name']), (case.evidence_ids, ['description']), (case.activity_ids, ['summary'])]
        self.env['res.users'].browse(self.user.id).write({'company_id': self.b.id, 'company_ids': [(6, 0, [self.b.id])]})
        for record, names in protected:
            with self.assertRaises(AccessError):
                record.with_user(self.user).with_context(allowed_company_ids=[self.b.id]).read(names)
        with self.assertRaises(AccessError):
            case.with_user(self.outsider).message_post(body='Unauthorized')

    def test_p3_67_failed_submission_rolls_back(self):
        case = self.prepare()
        with patch.object(type(case), '_activity', side_effect=ValidationError('Controlled activity failure')):
            with self.assertRaises(ValidationError):
                case.action_submit_resolution()
        self.assertEqual(case.status, 'investigating')
        self.assertFalse(case.proposal_ids)

    def test_p3_68_70_stock_invariants(self):
        case = self.prepare()
        def fingerprints():
            values = []
            for table in ('stock_move', 'stock_move_line', 'stock_quant', 'product_value', 'account_move', 'account_move_line'):
                self.cr.execute('SELECT to_regclass(%s)', [table])
                if self.cr.fetchone()[0]:
                    self.cr.execute('SELECT md5(COALESCE(string_agg(t::text, %s ORDER BY id), %s)) FROM ' + table + ' t', ['', ''])
                    values.append((table, self.cr.fetchone()[0]))
            return values
        self.env.flush_all()
        before = fingerprints()
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.env.flush_all()
        self.assertEqual(before, fingerprints())

    def test_p3_17_verified_dispatch_attribution(self):
        picking = self.env['stock.picking'].create({'picking_type_id': self.wa.int_type_id.id,
            'location_id': self.wa.lot_stock_id.id, 'location_dest_id': self.company_transit.id})
        first = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 100)
        second = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 50)
        (first | second).write({'picking_id': picking.id})
        first.date = second.date - timedelta(days=1)
        receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 100)
        receipt.move_orig_ids = first
        journey = self.sync(first)
        journey._refresh_aging(second.date + timedelta(hours=24))
        self.assertEqual(journey.line_ids.outstanding, 50)
        self.assertEqual(journey.aging_confidence, 'exact')
        self.assertEqual(journey.age_hours, 24)
        self.assertEqual(journey.oldest_outstanding_at, second.date)
        self.assertEqual(journey.aging_details[0]['remaining_min'], 50)
        receipt.move_orig_ids = first | second
        journey.action_refresh()
        journey._refresh_aging(second.date + timedelta(hours=25))
        self.assertEqual(journey.line_ids.outstanding, 50)
        self.assertEqual(journey.aging_confidence, 'uncertain')
        self.assertEqual(journey.youngest_age_hours, 25)
        self.assertEqual(journey.age_hours, 49)
        self.assertEqual(journey.deadline_status, 'possibly_overdue')

    def test_p3_23_25_automatic_tracking_findings(self):
        self.policy.auto_create_cases = True
        for product in [self.lot_product, self.serial_product]:
            lot1 = self.env['stock.lot'].create({'name': 'P3-dispatch-' + str(product.id), 'product_id': product.id, 'company_id': self.a.id})
            lot2 = self.env['stock.lot'].create({'name': 'P3-receipt-' + str(product.id), 'product_id': product.id, 'company_id': self.a.id})
            dispatch = self.completed_move(product, self.wa.lot_stock_id, self.company_transit, 1, lot1)
            receipt = self.completed_move(product, self.company_transit, self.w2.lot_stock_id, 1, lot2)
            receipt.move_orig_ids = dispatch
            journey = self.sync(dispatch)
            self.assertIn('unexpected_' + product.tracking, journey.discrepancy_ids.mapped('discrepancy_type'))
            self.assertEqual(journey.line_ids.filtered(lambda l: l.lot_id == lot1).outstanding, 1)
        dispatch = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 10)
        receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 12)
        receipt.move_orig_ids = dispatch
        journey = self.sync(dispatch)
        self.assertIn('excess_receipt', journey.discrepancy_ids.mapped('discrepancy_type'))
        self.assertEqual(journey.deadline_status, 'completion_uncertain')

    def test_p3_27_quantities_change_same_finding_case(self):
        self.policy.auto_create_cases = True
        journey, dispatch, receipt = self.route()
        receipt._action_cancel()
        journey.action_refresh()
        case = journey.discrepancy_ids
        original_id = case.id
        later = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 4)
        later.move_orig_ids = dispatch
        journey.action_refresh()
        self.assertEqual(journey.discrepancy_ids.id, original_id)
        self.assertEqual(case.quantity, 6)
        self.assertEqual(case.original_quantity, 10)
        self.assertTrue(self.env['gt.transit.audit'].search([('discrepancy_id', '=', original_id), ('event_type', '=', 'source_facts_changed')]))

    def test_p3_47_duplicate_allocation_across_cases(self):
        journey = self.route()[0]
        first = self.prepare(self.case(journey), 6)
        first.action_submit_resolution()
        first.with_user(self.reviewer).action_approve_resolution(proposal_id=first.current_proposal_id.id, revision=first.case_revision)
        second = self.prepare(self.case(journey), 5)
        with self.assertRaises(ValidationError):
            second.action_submit_resolution()
        relabelled = self.prepare(self.case(journey, kind='other', quantity=5), 5)
        with self.assertRaises(ValidationError):
            relabelled.action_submit_resolution()

    def test_p3_resolution_eligibility_cannot_claim_unrelated_receipt(self):
        case = self.prepare(resolution='received_later')
        with self.assertRaises(ValidationError):
            case.action_submit_resolution()
        other = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 10)
        case.write({'stock_move_ids': [(6, 0, other.ids)]})
        with self.assertRaises(ValidationError):
            case.action_submit_resolution()

    def test_p3_disappeared_finding_invalidates_submission(self):
        self.policy.auto_create_cases = True
        journey, dispatch, receipt = self.route()
        receipt._action_cancel()
        journey.action_refresh()
        case = self.prepare(journey.discrepancy_ids)
        case.action_submit_resolution()
        proposal = case.current_proposal_id
        later = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 10)
        later.move_orig_ids = dispatch
        journey.action_refresh()
        self.assertEqual(case.status, 'investigating')
        self.assertEqual(proposal.decision, 'invalidated')
        self.assertFalse(case.finding_present)
        self.assertEqual(case.quantity, 0)

    def test_p3_context_and_follower_security(self):
        case = self.case()
        attachment = self.env['ir.attachment'].with_user(self.user).with_context(
            default_public=True, default_access_token='forged', default_res_model=case._name, default_res_id=case.id).create({
            'name': 'private', 'raw': b'case private data'})
        self.assertFalse(attachment.public)
        self.assertFalse(attachment.access_token)
        with self.assertRaises(AccessError):
            case.message_subscribe(partner_ids=self.outsider.partner_id.ids)
        with self.assertRaises(AccessError):
            case.message_post(body='private', partner_ids=self.outsider.partner_id.ids)

    def test_p3_received_later_and_documentation_resolution(self):
        for resolution in ['received_later', 'documentation_correction']:
            journey, dispatch, _ = self.route()
            case = self.case(journey)
            later = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 10)
            later.move_orig_ids = dispatch
            journey.action_refresh()
            case = self.prepare(case, 0, resolution)
            case.write({'stock_move_ids': [(6, 0, later.ids)]})
            case.action_submit_resolution()
            case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
            self.assertEqual(case.status, 'resolved')
            self.assertEqual(journey.line_ids.outstanding, 0)

    def test_p3_return_resolution_requires_actual_return(self):
        journey, dispatch, _ = self.route()
        case = self.case(journey)
        returned = self.completed_move(self.product, self.company_transit, self.wa.lot_stock_id, 10)
        returned.origin_returned_move_id = dispatch
        journey.action_refresh()
        journey._refresh_aging(returned.date + timedelta(hours=100))
        self.assertEqual(journey.completion_at, returned.date)
        duration = journey.actual_duration_hours
        journey._refresh_aging(returned.date + timedelta(hours=200))
        self.assertEqual(journey.actual_duration_hours, duration)
        case = self.prepare(case, 0, 'returned_to_source')
        case.write({'stock_move_ids': [(6, 0, returned.ids)]})
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.assertEqual(journey.line_ids.dispatch_reversals, 10)
        self.assertEqual(case.status, 'resolved')
        residual, dispatched, _ = self.route()
        report = self.case(residual)
        partial_return = self.completed_move(self.product, self.company_transit, self.wa.lot_stock_id, 4)
        partial_return.origin_returned_move_id = dispatched
        residual.action_refresh()
        report = self.prepare(report, 4, 'returned_to_source')
        report.write({'stock_move_ids': [(6, 0, partial_return.ids)]})
        with self.assertRaises(ValidationError):
            report.action_submit_resolution()
        self.assertEqual(residual.line_ids.outstanding, 6)
        self.assertEqual(report.approved_quantity, 0)

    def test_p3_matching_review_resolution(self):
        journey, _, _ = self.route()
        case = self.case(journey)
        receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 10)
        wizard = self.env['gt.transit.match.wizard'].with_user(self.manager).create({
            'reconciliation_id': journey.id, 'move_line_id': receipt.move_line_ids.id,
            'quantity': 10, 'justification': 'Verified signed receipt explicitly establishes this shipment.'})
        wizard.action_preview()
        wizard.action_confirm()
        link = journey.move_link_ids.filtered(lambda l: l.attribution_method == 'manual')
        case = self.prepare(case, 0, 'matching_correction')
        case.write({'matching_link_id': link.id})
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.assertEqual(case.status, 'resolved')
        self.assertEqual(journey.line_ids.outstanding, 0)

    def test_p3_batch_service_authorization(self):
        journey = self.route()[0]
        service = self.env['gt.transit.batch'].with_user(self.manager)
        self.assertEqual(service._financial_inputs(journey)['lines'][0]['reference_uom_id'], self.product.uom_id.id)
        self.assertIn(journey, service._aging_candidates(self.a))
        with self.assertRaises(AccessError):
            service.with_user(self.user)._eligible_overdue(self.a)
        with self.assertRaises(ValidationError):
            service._aging_candidates(self.a, limit=101)

    def test_p3_stale_review_dialog_cannot_approve_new_submission(self):
        case = self.prepare()
        case.action_submit_resolution()
        reviewer = case.with_user(self.reviewer)
        action = reviewer.action_approve_resolution()
        wizard = self.env['gt.transit.case.review.wizard'].with_user(self.reviewer).with_context(action['context']).create({})
        original = wizard.proposal_id
        case.action_withdraw_resolution()
        case.action_submit_resolution()
        self.assertNotEqual(original, case.current_proposal_id)
        with self.assertRaises(UserError):
            wizard.action_apply()
        self.assertEqual(case.current_proposal_id.decision, 'pending')
        renewed = reviewer.action_approve_resolution()
        fresh = self.env['gt.transit.case.review.wizard'].with_user(self.reviewer).with_context(renewed['context']).create({})
        fresh.action_apply()
        self.assertEqual(case.status, 'resolved')

    def test_p3_manual_reports_keep_their_declared_scope(self):
        journey, dispatch, _ = self.route()
        nonquantity = self.env['gt.transit.discrepancy'].with_user(self.manager).create({
            'reconciliation_id': journey.id, 'line_id': journey.line_ids.id,
            'discrepancy_type': 'other', 'description': 'Documentation needs review.'})
        physical_report = self.env['gt.transit.discrepancy'].with_user(self.manager).create({
            'reconciliation_id': journey.id, 'line_id': journey.line_ids.id,
            'discrepancy_type': 'other', 'quantity': 3, 'description': 'Three cartons reported affected.'})
        receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 2)
        receipt.move_orig_ids = dispatch
        journey.action_refresh()
        self.assertEqual(nonquantity.quantity, 0)
        self.assertEqual(nonquantity.uom_id, self.product.uom_id)
        self.assertEqual(physical_report.quantity, 3)

    def test_p3_21_partial_receipt_not_loss(self):
        self.policy.auto_create_cases = True
        journey, _, _ = self.route(received=4)
        self.assertEqual(journey.line_ids.outstanding, 6)
        self.assertFalse(journey.discrepancy_ids)
        self.assertEqual(journey.physical_status, 'partially_received')

    def test_p3_55_other_product_receipt_does_not_reopen_case(self):
        picking = self.env['stock.picking'].create({'picking_type_id': self.wa.int_type_id.id,
            'location_id': self.wa.lot_stock_id.id, 'location_dest_id': self.company_transit.id})
        first = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 10)
        other_product = self.env['product.product'].create({'name': 'Unrelated product', 'is_storable': True})
        second = self.completed_move(other_product, self.wa.lot_stock_id, self.company_transit, 5)
        (first | second).write({'picking_id': picking.id})
        self.env['stock.move'].create({'company_id': self.a.id, 'product_id': self.product.id,
            'uom_id': self.product.uom_id.id, 'product_uom_qty': 10, 'location_id': self.company_transit.id,
            'location_dest_id': self.w2.lot_stock_id.id, 'move_orig_ids': [(6, 0, first.ids)]})._action_confirm(merge=False)
        journey = self.sync(first)
        affected = journey.line_ids.filtered(lambda line: line.product_id == self.product)
        case = self.env['gt.transit.discrepancy'].with_user(self.manager).create({
            'reconciliation_id': journey.id, 'line_id': affected.id, 'discrepancy_type': 'shortage',
            'quantity': 10, 'responsible_id': self.user.id})
        case = self.prepare(case)
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        previous_revision = journey.source_revision
        receipt = self.completed_move(other_product, self.company_transit, self.w2.lot_stock_id, 5)
        receipt.move_orig_ids = second
        journey.action_refresh()
        self.assertNotEqual(journey.source_revision, previous_revision)
        self.assertEqual(case.status, 'resolved')

    def test_p3_severity_override_and_stale_assignment(self):
        case = self.case()
        action = case.action_assign_investigator()
        wizard = self.env['gt.transit.case.review.wizard'].with_user(self.manager).with_context(action['context']).create({
            'responsible_id': self.manager.id})
        case.action_assign_investigator(self.reviewer.id)
        with self.assertRaises(UserError):
            wizard.action_apply()
        self.assertEqual(case.responsible_id, self.reviewer)
        with self.assertRaises(AccessError):
            case.with_user(self.user).action_override_severity('critical', 'Investigation escalation.')
        action = case.action_override_severity()
        severity = self.env['gt.transit.case.review.wizard'].with_user(self.manager).with_context(action['context']).create({
            'severity': 'critical'})
        with self.assertRaises(ValidationError):
            severity.action_apply()
        severity.explanation = 'Tracking evidence requires immediate senior investigation.'
        severity.action_apply()
        self.assertEqual(case.severity, 'critical')

    def test_p3_late_partial_receipt_renews_scope_without_double_allocation(self):
        journey, dispatch, _ = self.route()
        case = self.prepare(self.case(journey))
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        original = case.current_proposal_id
        receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 4)
        receipt.move_orig_ids = dispatch
        journey.action_refresh()
        self.assertTrue(case.source_review_required)
        self.assertEqual(case.quantity, 6)
        self.assertEqual(case.remaining_quantity, 6)
        self.assertEqual(case.approved_quantity, 10)
        case.action_start_investigation()
        case.write({'resolution_type': 'administrative_acknowledgment', 'proposed_quantity': 0,
            'proposed_resolution': 'Review revised facts and acknowledge the remaining six outstanding units without allocating units twice.'})
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.assertEqual(original.decision, 'approved')
        self.assertEqual(case.current_proposal_id.approved_quantity, 0)
        self.assertEqual(case.approved_quantity, 10)
        self.assertEqual(journey.line_ids.outstanding, 6)
        self.assertEqual(case.status, 'resolved')

    def test_p3_revoked_role_cannot_retain_mail_or_evidence_access(self):
        case = self.case()
        evidence = self.evidence(case)
        message = case.with_user(self.user).message_post(body='Private investigation before role revocation.')
        activities = case.activity_ids
        protected = [(evidence.attachment_id, ['name']), (activities, ['summary']), (message, ['body'])]
        role = self.env.ref('gt_stock_transit_reconciliation.group_user')
        self.user.write({'group_ids': [(3, role.id), (4, self.env.ref('base.group_user').id),
                                      (4, self.env.ref('stock.group_stock_user').id)]})
        self.assertFalse(self.user.has_group('gt_stock_transit_reconciliation.group_user'))
        for records, names in protected:
            with self.assertRaises(AccessError):
                records.with_user(self.user).read(names)
            self.assertEqual(self.env[records._name].with_user(self.user).search_count([('id', 'in', records.ids)]), 0)
        posted = case.message_post(body='New private investigation after role revocation.')
        self.assertFalse(posted.notification_ids.filtered(lambda notification: notification.res_partner_id == self.user.partner_id))

    def test_p3_manual_damage_scope_correction_preserves_original_report(self):
        journey = self.route()[0]
        vals = {'reconciliation_id': journey.id, 'line_id': journey.line_ids.id, 'discrepancy_type': 'damage',
            'quantity': 2, 'damage_location': 'transit', 'discovery_date': fields.Date.today(),
            'description': 'Carrier reported a damaged carton.', 'responsible_id': self.user.id}
        cases = self.env['gt.transit.discrepancy'].with_user(self.manager).create([vals, vals])
        self.assertTrue(all(cases.mapped('damage_overlap')))
        report = cases[1].with_user(self.user)
        self.assertEqual(report.allocation_pool, 'condition:damage')
        self.assertTrue(report.scope_initialized)
        report.action_start_investigation()
        report.action_revise_reported_scope(0, 'Duplicate carrier report; the first report covers this carton.', report.case_revision)
        self.assertEqual(report.original_quantity, 2)
        self.assertEqual(report.quantity, 0)
        self.assertFalse(any(cases.mapped('damage_overlap')))
        self.evidence(report)
        report.write({'reason_id': self.reason.id, 'resolution_type': 'administrative_acknowledgment',
            'root_cause': 'Duplicate carton report.', 'proposed_quantity': 0,
            'proposed_resolution': 'Close the duplicate report after independent review.'})
        report.action_submit_resolution()
        report.with_user(self.reviewer).action_approve_resolution(proposal_id=report.current_proposal_id.id, revision=report.case_revision)
        self.assertEqual(report.status, 'resolved')
        self.assertEqual(journey.line_ids.outstanding, 10)
        with self.assertRaises(UserError):
            report.action_revise_reported_scope(1, 'Attempt to edit an approved report.')

    def test_p3_reclassification_uses_current_allocation_not_historical_total(self):
        case = self.prepare()
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        old = case.current_proposal_id
        manager_case = case.with_user(self.manager)
        manager_case.review_explanation = 'Carrier evidence requires a corrected administrative classification.'
        manager_case.action_reopen_case()
        self.assertEqual(case.active_approved_quantity, 0)
        self.assertEqual(old.validity, 'superseded')
        case.action_start_investigation()
        case.write({'resolution_type': 'administrative_acknowledgment', 'proposed_quantity': 10})
        with self.assertRaises(ValidationError):
            case.action_submit_resolution()
        case.write({'proposed_quantity': 0})
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.assertEqual(case.approved_quantity, 10)
        self.assertEqual(case.active_approved_quantity, 10)
        self.assertEqual(old.approved_quantity, 10)
        self.assertEqual(case.line_id.outstanding, 10)


from odoo import fields
