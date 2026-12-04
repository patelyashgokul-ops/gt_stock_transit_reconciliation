"""Phase 4 tests reuse real stock operations and the existing isolated fixtures."""
from datetime import timedelta
from unittest.mock import patch
from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from .common import TransitCase
from .test_backorders import TestBackorders
from .test_phase3 import TestPhase3
from odoo.tests.common import new_test_user


class TestPhase4(TransitCase):
    isolated_company = True
    picking = TestBackorders.picking
    complete = TestBackorders.complete
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cfg = cls.env['gt.transit.automation.config'].with_user(cls.manager).create({
            'company_id': cls.a.id, 'enabled': True, 'batch_size': 5,
            'investigator_id': cls.user.id, 'reviewer_id': cls.manager.id})
        cls.service = cls.env['gt.transit.automation'].with_user(cls.manager).with_context(allowed_company_ids=cls.a.ids)
        cls.jobs = cls.env['gt.transit.sync.job'].with_user(cls.manager)
        cls.financial = cls.env['gt.transit.exposure'].with_user(cls.manager)
        cls.product.with_company(cls.a).standard_price = 25

    def route(self, dispatched=100, received=0, product=None):
        product = product or self.product
        d = self.completed_move(product, self.wa.lot_stock_id, self.company_transit, dispatched)
        r = self.env['stock.move'].create({'company_id': self.a.id, 'product_id': product.id,
            'uom_id': product.uom_id.id, 'product_uom_qty': dispatched, 'location_id': self.company_transit.id,
            'location_dest_id': self.w2.lot_stock_id.id, 'move_orig_ids': [(6, 0, d.ids)]})
        r._action_confirm(merge=False)
        if received:
            self.env['stock.move.line'].create({'move_id': r.id, 'company_id': self.a.id,
                'product_id': product.id, 'uom_id': product.uom_id.id, 'quantity': received,
                'location_id': self.company_transit.id, 'location_dest_id': self.w2.lot_stock_id.id})
            r.picked = True
            r._action_done()
        return d, r

    def request(self, move):
        return self.jobs._request(move.with_user(self.manager))

    def process(self):
        return self.service._process(self.cfg)

    def sync(self, move):
        job = self.request(move)
        self.process()
        self.assertEqual(job.state, 'completed', job.error_summary)
        return job.reconciliation_id

    def wizard(self, **values):
        now = fields.Datetime.now()
        return self.env['gt.transit.sync.wizard'].with_user(self.manager).create(dict({
            'company_id': self.a.id, 'date_from': now - timedelta(days=2), 'date_to': now + timedelta(days=1),
            'source_warehouse_id': self.wa.id, 'destination_warehouse_id': self.w2.id}, **values))

    def test_p4_01_03_48_49_69_automatic_partial_complete(self):
        d, r = self.route(received=60)
        j = self.sync(d)
        self.assertEqual(j.line_ids.outstanding, 40)
        self.assertEqual(j.exposure_ids.filtered('current').value, 1000)
        extra = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 40)
        extra.move_orig_ids = d
        self.request(extra)
        self.process()
        self.assertEqual(j.physical_status, 'matched')
        self.assertEqual(j.exposure_ids.filtered('current').value, 0)
        self.assertEqual(self.env['gt.transit.reconciliation'].search_count([('anchor_move_id', '=', d.id)]), 1)

    def test_p4_02_receipt_requests_same_journey(self):
        d, r = self.route(received=20)
        j = self.sync(d)
        self.assertEqual(self.sync(r), j)
        self.assertEqual(j.line_ids.outstanding, 80)

    def test_p4_05_cancelled_receipt(self):
        d, r = self.route()
        j = self.sync(d)
        r._action_cancel()
        self.request(r)
        self.sync(d)
        self.assertEqual(j.line_ids.outstanding, 100)
        self.assertEqual(self.env['gt.transit.reconciliation'].search_count([
            ('company_id', '=', self.a.id), ('anchor_move_id', '!=', False)]), 1)

    def test_p4_07_irrelevant_excluded(self):
        move = self.completed_move(self.product, self.wa.lot_stock_id, self.w2.lot_stock_id)
        self.assertFalse(self.request(move))

    def test_p4_08_rollback_no_false_work(self):
        class Abort(Exception):
            pass
        before = self.jobs.search_count([])
        with self.assertRaises(Abort), self.env.cr.savepoint():
            d, r = self.route()
            self.request(d)
            self.process()
            raise Abort()
        self.assertEqual(self.jobs.search_count([]), before)
        self.assertFalse(self.env['gt.transit.reconciliation'].search([('anchor_move_id', '=', d.id)]))

    def test_p4_09_dedup_generations(self):
        d, r = self.route()
        one = self.request(d)
        two = self.request(d)
        self.assertEqual(one, two)
        self.assertEqual(two.generation, 2)
        self.process()
        self.assertEqual(two.completed_generation, 2)

    def test_p4_10_batch_size(self):
        self.cfg.write({'batch_size': 2})
        for i in range(3):
            self.request(self.route()[0])
        self.assertEqual(self.process(), 2)
        self.assertEqual(self.jobs.search_count([('state', '=', 'pending')]), 1)

    def test_p4_11_disabled(self):
        d, r = self.route()
        job = self.request(d)
        self.cfg.write({'enabled': False})
        self.assertEqual(self.process(), 0)
        self.assertEqual(job.state, 'pending')

    def test_p4_12_new_generation_after_processing(self):
        d, r = self.route()
        job = self.request(d)
        self.process()
        generation = job.completed_generation
        self.request(d)
        self.assertEqual(job.state, 'pending')
        self.assertGreater(job.generation, generation)
        self.process()
        self.assertEqual(job.completed_generation, job.generation)

    def test_p4_13_15_discovery_durable_checkpoint(self):
        d, r = self.route(received=20)
        old = fields.Datetime.now() - timedelta(minutes=10)
        self.cfg.sudo().write({'discovery_at': old - timedelta(minutes=1), 'initialized_at': old - timedelta(days=1)})
        # Deterministic source modification timestamp, not system clock mutation.
        self.env.flush_all()
        self.env.cr.execute('UPDATE stock_move SET write_date=%s WHERE id IN %s', [old, tuple((d | r).ids)])
        (d | r).invalidate_recordset()
        self.service._discover(self.cfg)
        self.assertTrue(self.jobs.search([('source_id', '=', d.id)]))
        self.assertGreaterEqual(self.cfg.discovery_at, old)
        self.assertTrue(self.jobs.search([('state', '=', 'pending')]))

    def test_p4_14_old_completed_source_modified(self):
        d, r = self.route()
        d.date = fields.Datetime.now() - timedelta(days=180)
        old = fields.Datetime.now() - timedelta(minutes=5)
        self.cfg.sudo().write({'discovery_at': old - timedelta(minutes=1)})
        self.env.flush_all()
        self.env.cr.execute('UPDATE stock_move SET write_date=%s WHERE id=%s', [old, d.id])
        d.invalidate_recordset()
        self.service._discover(self.cfg)
        self.assertTrue(self.jobs.search([('source_id', '=', d.id)]))

    def test_p4_16_17_preview_read_only(self):
        self.route(received=20)
        counts = {name: self.env[name].search_count([]) for name in ['gt.transit.reconciliation', 'gt.transit.exposure',
            'gt.transit.discrepancy', 'mail.activity', 'gt.transit.sync.job']}
        wizard = self.wizard()
        wizard.action_preview()
        self.assertIn('Eligible: 1;', wizard.preview)
        for name, count in counts.items():
            self.assertEqual(self.env[name].search_count([]), count)

    def test_p4_18_invalid_range(self):
        wizard = self.wizard(date_from=fields.Datetime.now() + timedelta(days=5))
        with self.assertRaises(ValidationError):
            wizard.action_execute()

    def test_p4_19_route_filters(self):
        self.route()
        other = self.env['stock.warehouse'].create({'name': 'P4 other', 'code': 'P4O', 'company_id': self.a.id})
        wizard = self.wizard(source_warehouse_id=other.id)
        wizard.action_preview()
        self.assertIn('Eligible: 0;', wizard.preview)

    def test_p4_20_22_history_outside_range_and_idempotence(self):
        d, r = self.route(received=80)
        d.date = fields.Datetime.now() - timedelta(days=30)
        wizard = self.wizard(date_from=d.date - timedelta(hours=1), date_to=d.date + timedelta(hours=1))
        for i in range(2):
            action = wizard.action_execute()
            run = self.env['gt.transit.sync.run'].with_user(self.manager).browse(action['res_id'])
            self.process()
            run.action_continue()
            self.assertEqual(run.state, 'completed')
            self.assertEqual(run.processed_count, 1)
        j = self.jobs.search([('source_id', '=', d.id)]).reconciliation_id
        self.assertEqual(j.line_ids.outstanding, 20)
        self.assertEqual(self.env['gt.transit.reconciliation'].search_count([('anchor_move_id', '=', d.id)]), 1)

    def test_p4_25_26_75_unauthorized_historical(self):
        wizard = self.wizard()
        with self.assertRaises(AccessError):
            wizard.with_user(self.user).action_preview()
        wizard.company_id = self.b
        with self.assertRaises(AccessError):
            wizard.action_execute()

    def test_p4_28_29_30_34_failure_rollback_isolation(self):
        d, r = self.route()
        job = self.request(d)
        engine = type(self.service.env['gt.transit.engine'])
        original = engine._calculate
        def fail_after_write(model, *args):
            original(model, *args)
            raise RuntimeError('controlled failure: private content must not be logged')
        with patch.object(engine, '_calculate', fail_after_write):
            self.process()
        self.assertEqual(job.state, 'retry_scheduled')
        self.assertNotIn('private', job.error_summary)
        self.assertFalse(job.reconciliation_id)
        self.assertFalse(self.env['gt.transit.reconciliation'].search([('anchor_move_id', '=', d.id)]))
        job.sudo().write({'next_at': fields.Datetime.now()})
        self.process()
        self.assertEqual(job.state, 'completed')
        self.assertEqual(job.attempts, 2)

    def test_p4_31_32_permanent_manual_retry(self):
        d, r = self.route()
        job = self.request(d)
        with patch.object(type(self.service.env['gt.transit.engine']), '_sync_moves', side_effect=ValidationError('invalid')):
            self.process()
        self.assertEqual(job.state, 'failed')
        self.process()
        self.assertEqual(job.attempts, 1)
        job.action_retry()
        self.process()
        self.assertEqual(job.state, 'completed')

    def test_p4_retry_limit_not_reset_by_polling(self):
        d, r = self.route()
        job = self.request(d)
        job.sudo().write({'max_attempts': 1})
        with patch.object(type(self.service.env['gt.transit.engine']), '_sync_moves', side_effect=RuntimeError('controlled')):
            self.process()
        self.assertEqual(job.state, 'failed')
        self.request(d)
        self.assertEqual(job.state, 'failed')
        self.assertEqual(job.attempts, 1)

    def test_p4_36_38_40_41_42_43_aging_cases(self):
        self.env['gt.transit.route.policy'].with_user(self.manager).create({'name': 'P4 48 hours', 'company_id': self.a.id,
            'source_warehouse_id': self.wa.id, 'destination_warehouse_id': self.w2.id, 'transit_location_id': self.company_transit.id,
            'duration_hours': 48, 'warning_hours': 12, 'responsible_id': self.user.id, 'auto_create_cases': True})
        d, r = self.route()
        d.date = fields.Datetime.now() - timedelta(hours=50)
        j = self.sync(d)
        self.assertEqual(j.deadline_status, 'overdue')
        self.assertEqual(len(j.discrepancy_ids), 1)
        activities = j.discrepancy_ids.activity_ids
        self.service._monitor(self.cfg)
        self.process()
        self.assertEqual(len(j.discrepancy_ids), 1)
        self.assertEqual(j.discrepancy_ids.activity_ids, activities)

    def test_p4_37_completed_duration_fixed(self):
        d, r = self.route(received=100)
        d.date = fields.Datetime.now() - timedelta(hours=10)
        j = self.sync(d)
        duration = j.actual_duration_hours
        j._refresh_aging(reference=fields.Datetime.now() + timedelta(days=10))
        self.assertEqual(j.actual_duration_hours, duration)

    def test_p4_43_completed_activity_not_recreated(self):
        d, r = self.route()
        j = self.sync(d)
        case = self.env['gt.transit.discrepancy'].with_user(self.manager).create({'reconciliation_id': j.id,
            'discrepancy_type': 'shortage', 'line_id': j.line_ids.id, 'quantity': 10,
            'uom_id': self.product.uom_id.id, 'responsible_id': self.user.id})
        case.activity_ids.action_feedback(feedback='Acknowledged')
        case._activity('assigned', self.user)
        self.assertFalse(case.activity_ids)

    def test_p4_52_excess_never_negative(self):
        d, r = self.route(received=105)
        j = self.sync(d)
        self.assertEqual(j.exposure_ids.filtered('current').value, 0)

    def test_p4_58_60_cost_availability(self):
        d, r = self.route()
        for cost, status in [(0, 'zero_unverified'), (-3, 'invalid'), (25, 'known')]:
            self.product.with_company(self.a).standard_price = cost
            j = self.sync(d)
            current = j.exposure_ids.filtered('current')
            self.assertEqual(current.cost_status, status)
            if status != 'known':
                self.assertTrue(current.warning)
                self.assertEqual(current.value, 0)
                self.assertEqual(self.financial.get_totals(self.a.ids)[0]['missing_cost_count'], 1)

    def test_p4_61_63_cost_snapshots(self):
        d, r = self.route(received=80)
        j = self.sync(d)
        old = j.exposure_ids.filtered('current')
        self.assertEqual(old.value, 500)
        self.product.with_company(self.a).standard_price = 30
        j.action_refresh_exposure()
        current = j.exposure_ids.filtered('current')
        self.assertEqual(current.value, 600)
        self.assertFalse(old.current)
        self.assertEqual(current.previous_id, old)
        self.assertEqual(current.actor_id, self.manager)
        count = len(j.exposure_ids)
        j.action_refresh_exposure()
        self.assertEqual(len(j.exposure_ids), count)

    def test_p4_66_multiple_cases_no_double_value(self):
        d, r = self.route(received=80)
        j = self.sync(d)
        for kind in ('shortage', 'other'):
            self.env['gt.transit.discrepancy'].with_user(self.manager).create({'reconciliation_id': j.id,
                'discrepancy_type': kind, 'quantity': 1, 'line_id': j.line_ids.id,
                'uom_id': self.product.uom_id.id, 'description': 'Independent report'})
        self.assertEqual(self.financial.get_totals(self.a.ids)[0]['known_value'], 500)

    def test_p4_70_owner_excluded(self):
        d, r = self.route()
        owner = self.env['res.partner'].create({'name': 'P4 stock owner'})
        d.move_line_ids.owner_id = owner
        j = self.sync(d)
        current = j.exposure_ids.filtered('current')
        self.assertIn('third_party', current.mapped('cost_status'))
        self.assertEqual(sum(current.mapped('value')), 0)

    def test_p4_71_73_financial_security(self):
        self.user.group_ids |= self.env.ref('base.group_allow_export')
        d, r = self.route()
        j = self.sync(d)
        rows = j.exposure_ids.with_user(self.user)
        for operation in [lambda: rows.read(['unit_cost']), lambda: rows.export_data(['value']),
            lambda: rows.search_count([('value', '>', 0)]), lambda: rows.get_totals(self.a.ids),
            lambda: rows.get_breakdown(self.a.ids, ['product_id']),
            lambda: j.with_user(self.user).read(['exposure_ids']),
            lambda: j.with_user(self.user).search_count([('exposure_ids.value', '>', 0)])]:
            with self.assertRaises(AccessError):
                operation()

    def test_p4_74_unauthorized_work_actions(self):
        d, r = self.route()
        job = self.request(d)
        with self.assertRaises(AccessError):
            job.with_user(self.user).action_cancel()
        with self.assertRaises(AccessError):
            self.cfg.with_user(self.user).action_process()
        with self.assertRaises(AccessError):
            self.jobs.with_user(self.user)._request(d)
        with self.assertRaises(AccessError):
            self.service.with_user(self.user)._cron_sync()
        with self.assertRaises(AccessError):
            self.service._cron_sync()

    def test_p4_configuration_validation(self):
        for values in [{'batch_size': 0}, {'batch_size': 101}, {'max_attempts': 11}, {'retry_minutes': -1},
                {'retention_days': 0}, {'reviewer_id': self.user.id}, {'investigator_id': self.outsider.id}]:
            with self.assertRaises(ValidationError), self.env.cr.savepoint():
                self.cfg.write(values)

    def test_p4_83_cleanup_preserves_business(self):
        d, r = self.route()
        j = self.sync(d)
        execution = self.env['gt.transit.sync.execution'].search([('job_id.reconciliation_id', '=', j.id)])
        execution.sudo().write({'completed_at': fields.Datetime.now() - timedelta(days=100)})
        self.env['gt.transit.sync.execution'].with_user(self.manager)._cleanup(self.cfg)
        self.assertFalse(execution.exists())
        self.assertTrue(j.exists())
        self.assertTrue(j.exposure_ids)
        self.assertTrue(j.move_link_ids)

    def test_p4_84_87_stock_invariants(self):
        d, r = self.route(received=20)
        self.env.flush_all()
        def snapshot():
            result = {}
            for table in ['stock_move', 'stock_move_line', 'stock_quant']:
                self.env.cr.execute('SELECT * FROM ' + table + ' ORDER BY id')
                result[table] = self.env.cr.fetchall()
            return result
        before = snapshot()
        self.sync(d)
        self.assertEqual(snapshot(), before)

    def test_p4_cron_definitions(self):
        for name, number, unit in [('incremental', 15, 'minutes'), ('aging', 1, 'hours'), ('reminders', 1, 'days')]:
            cron = self.env.ref('gt_stock_transit_reconciliation.cron_transit_' + name)
            self.assertEqual(cron.interval_number, number)
            self.assertEqual(cron.interval_type, unit)
            self.assertNotEqual(cron.user_id.id, 1)
            self.assertTrue(cron.user_id.has_group('gt_stock_transit_reconciliation.group_manager'))
            self.env['gt.transit.automation'].with_user(cron.user_id).check_access('write')

    def test_p4_04_native_backorders(self):
        self.env['stock.quant']._update_available_quantity(self.product, self.wa.lot_stock_id, 100)
        dispatch = self.picking(self.wa.lot_stock_id, self.company_transit)
        receipt = self.picking(self.company_transit, self.w2.lot_stock_id, origins=dispatch.move_ids, picking_type=self.w2.int_type_id)
        self.complete(dispatch, 80)
        j = self.sync(dispatch.move_ids)
        self.complete(receipt, 60)
        self.request(receipt.move_ids)
        self.process()
        self.assertEqual(j.line_ids.outstanding, 20)
        self.complete(dispatch.backorder_ids, 20)
        self.request(dispatch.backorder_ids.move_ids)
        self.process()
        self.assertEqual(j.line_ids.outstanding, 40)
        self.complete(receipt.backorder_ids, 40)
        self.request(receipt.backorder_ids.move_ids)
        self.process()
        self.assertEqual(j.physical_status, 'matched')

    def test_p4_06_50_51_native_returns(self):
        dispatch = self.picking(self.wa.lot_stock_id, self.company_transit)
        receipt = self.picking(self.company_transit, self.w2.lot_stock_id, 90, origins=dispatch.move_ids, picking_type=self.w2.int_type_id)
        self.complete(dispatch, 100)
        self.complete(receipt, 90)
        j = self.sync(dispatch.move_ids)
        returned = dispatch._create_return()
        returned.move_ids.product_uom_qty = 10
        returned.action_confirm()
        self.complete(returned, 10)
        self.request(returned.move_ids)
        self.process()
        self.assertEqual(j.line_ids.outstanding, 0)
        self.assertEqual(j.exposure_ids.filtered('current').value, 0)
        returned = receipt._create_return()
        returned.move_ids.product_uom_qty = 5
        returned.action_confirm()
        self.complete(returned, 5)
        self.request(returned.move_ids)
        self.process()
        self.assertEqual(j.line_ids.outstanding, 5)
        self.assertEqual(j.exposure_ids.filtered('current').value, 125)

    def test_p4_53_reference_uom(self):
        move = self.env['stock.move'].create({'company_id': self.a.id, 'product_id': self.product.id,
            'uom_id': self.pack_uom.id, 'product_uom_qty': 2, 'location_id': self.wa.lot_stock_id.id,
            'location_dest_id': self.company_transit.id})
        move._action_confirm()
        self.env['stock.move.line'].create({'move_id': move.id, 'company_id': self.a.id, 'product_id': self.product.id,
            'uom_id': self.pack_uom.id, 'quantity': 2, 'location_id': self.wa.lot_stock_id.id, 'location_dest_id': self.company_transit.id})
        move.picked = True
        move._action_done()
        self.env['stock.move'].create({'company_id': self.a.id, 'product_id': self.product.id, 'uom_id': self.product.uom_id.id,
            'product_uom_qty': 12, 'location_id': self.company_transit.id, 'location_dest_id': self.w2.lot_stock_id.id,
            'move_orig_ids': [(6, 0, move.ids)]})
        j = self.sync(move)
        self.assertEqual(j.line_ids.outstanding, 12)
        self.assertEqual(j.exposure_ids.filtered('current').value, 300)

    def test_p4_55_56_tracking_identity(self):
        for product in [self.lot_product, self.serial_product]:
            product.with_company(self.a).standard_price = 10
            lot = self.env['stock.lot'].create({'name': 'P4 tracked ' + str(product.id), 'product_id': product.id, 'company_id': self.a.id})
            d = self.completed_move(product, self.wa.lot_stock_id, self.company_transit, 1, lot)
            self.env['stock.move'].create({'company_id': self.a.id, 'product_id': product.id, 'uom_id': product.uom_id.id,
                'product_uom_qty': 1, 'location_id': self.company_transit.id, 'location_dest_id': self.w2.lot_stock_id.id,
                'move_orig_ids': [(6, 0, d.ids)]})
            j = self.sync(d)
            self.assertEqual(j.exposure_ids.filtered('current').value, 10)
            self.assertEqual(j.exposure_ids.filtered('current').lot_id, lot)

    def test_p4_zero_cost_attestation(self):
        self.product.with_company(self.a).standard_price = 0
        d, r = self.route()
        j = self.sync(d)
        self.env['gt.transit.zero.cost.wizard'].with_user(self.manager).create({'company_id': self.a.id,
            'product_id': self.product.id, 'reason': 'Donated stock has no company acquisition cost.'}).action_confirm()
        j.action_refresh_exposure()
        self.assertEqual(j.exposure_ids.filtered('current').cost_status, 'zero_verified')
        self.assertEqual(j.exposure_ids.filtered('current').value, 0)
        self.assertEqual(self.financial.get_totals(self.a.ids)[0]['missing_cost_count'], 0)

    def test_p4_43_47_reminders(self):
        d, r = self.route()
        j = self.sync(d)
        case = self.env['gt.transit.discrepancy'].with_user(self.manager).create({'reconciliation_id': j.id,
            'discrepancy_type': 'shortage', 'line_id': j.line_ids.id, 'quantity': 10,
            'uom_id': self.product.uom_id.id, 'responsible_id': self.user.id})
        self.env.flush_all()
        self.env.cr.execute('UPDATE gt_transit_discrepancy SET create_date=%s WHERE id=%s',
            [fields.Datetime.now() - timedelta(days=8), case.id])
        case.invalidate_recordset()
        case._set({'reminder_anchor_at': fields.Datetime.now() - timedelta(days=8)})
        notices = self.env['gt.transit.notice'].with_user(self.manager)
        for i in range(2):
            self.cfg.sudo().write({'reminder_id': 0})
            notices._remind(self.cfg)
        self.assertEqual(notices.search_count([('record_id', '=', case.id), ('event', '=', 'investigation_reminder')]), 1)
        self.assertFalse(notices._notify(case, 'investigation_reminder', self.outsider, case.case_revision))

    def test_p4_40_missing_policy_alert(self):
        d, r = self.route()
        j = self.sync(d)
        self.assertFalse(j.expected_arrival_at)
        self.assertEqual(j.deadline_status, 'no_policy')
        self.assertTrue(j.activity_ids)
        count = len(j.activity_ids)
        self.sync(d)
        self.assertEqual(len(j.activity_ids), count)

    def test_p4_57_68_76_77_company_costs(self):
        self.b.currency_id = self.env.ref('base.EUR') if self.a.currency_id != self.env.ref('base.EUR') else self.env.ref('base.USD')
        manager = new_test_user(self.env, login='p4_multi_manager', groups='gt_stock_transit_reconciliation.group_manager',
            company_id=self.a.id, company_ids=[(6, 0, (self.a | self.b).ids)])
        wa = self.env['stock.warehouse'].create({'name': 'P4 B source', 'code': 'P4BS', 'company_id': self.b.id})
        wb = self.env['stock.warehouse'].create({'name': 'P4 B destination', 'code': 'P4BD', 'company_id': self.b.id})
        self.product.with_company(self.b).standard_price = 70
        cfg = self.env['gt.transit.automation.config'].with_user(manager).with_context(allowed_company_ids=self.b.ids).create({'company_id': self.b.id, 'enabled': True})
        d = self.completed_move(self.product, wa.lot_stock_id, self.location, 10, company=self.b)
        self.env['stock.move'].create({'company_id': self.b.id, 'product_id': self.product.id, 'uom_id': self.product.uom_id.id,
            'product_uom_qty': 10, 'location_id': self.location.id, 'location_dest_id': wb.lot_stock_id.id,
            'move_orig_ids': [(6, 0, d.ids)]})
        service = self.env['gt.transit.automation'].with_user(manager).with_context(allowed_company_ids=self.b.ids).with_company(self.b)
        job = service.env['gt.transit.sync.job']._request(d.with_env(service.env))
        service._process(cfg)
        self.assertEqual(job.reconciliation_id.exposure_ids.filtered('current').unit_cost, 70)
        self.assertEqual(job.reconciliation_id.company_id, self.b)
        ja = self.sync(self.route()[0])
        self.assertEqual(ja.exposure_ids.filtered('current').unit_cost, 25)
        exposure = self.financial.with_user(manager).with_context(allowed_company_ids=(self.a | self.b).ids)
        self.assertEqual(len(exposure.get_totals((self.a | self.b).ids)), 2)
        self.assertNotIn(job.reconciliation_id, self.env['gt.transit.reconciliation'].with_user(self.manager).search([]))
        self.assertNotIn(job.reconciliation_id.exposure_ids, self.financial.search([]))
        breakdown = exposure.get_breakdown((self.a | self.b).ids, ['product_id', 'source_warehouse_id', 'destination_warehouse_id'])
        self.assertEqual(len({row['currency_id'] for row in breakdown}), 2)

    def test_p4_operational_aggregation_has_no_money(self):
        j = self.sync(self.route()[0])
        result = self.env['gt.transit.batch'].with_user(self.user).get_operational_summary(self.a.ids)[0]
        self.assertEqual(result['physical_status']['in_transit'], 1)
        self.assertNotIn('value', str(result))
        self.assertNotIn('cost', str(result))

    def test_p4_preview_counts_unique_journeys(self):
        other = self.env['product.product'].create({'name': 'P4 second picking product', 'is_storable': True})
        first, receipt = self.route()
        second, receipt2 = self.route(product=other)
        picking = self.env['stock.picking'].create({'company_id': self.a.id, 'picking_type_id': self.wa.int_type_id.id,
            'location_id': self.wa.lot_stock_id.id, 'location_dest_id': self.company_transit.id})
        (first | second).write({'picking_id': picking.id})
        wizard = self.wizard()
        wizard.action_preview()
        self.assertIn('Eligible: 2; existing: 0; potential new: 1;', wizard.preview)

    def test_p4_small_unit_cost_precision(self):
        self.product.with_company(self.a).standard_price = .00001
        j = self.sync(self.route(dispatched=100000)[0])
        current = j.exposure_ids.filtered('current')
        self.assertAlmostEqual(current.unit_cost, .00001, places=10)
        self.assertEqual(current.value, 1)

    def test_p4_unassigned_initial_activity(self):
        j = self.sync(self.route()[0])
        case = self.env['gt.transit.discrepancy'].with_user(self.manager).create({'reconciliation_id': j.id,
            'discrepancy_type': 'shortage', 'line_id': j.line_ids.id, 'quantity': 5,
            'uom_id': self.product.uom_id.id, 'description': 'Unassigned report'})
        self.assertFalse(case.responsible_id)
        self.env['gt.transit.notice'].with_user(self.manager)._remind(self.cfg)
        self.assertTrue(case.activity_ids.filtered(lambda a: a.user_id == self.manager))

    def test_p4_zero_outstanding_ambiguous_is_incomplete(self):
        receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 2)
        j = self.sync(receipt)
        current = j.exposure_ids.filtered('current')
        self.assertEqual(current.cost_status, 'uncertain')
        self.assertEqual(self.financial.get_totals(self.a.ids)[0]['uncertain_count'], 1)

    def test_p4_known_source_boundary_correction_is_registered(self):
        d, r = self.route()
        j = self.sync(d)
        d.location_dest_id = self.wa.wh_output_stock_loc_id
        job = self.jobs._request(d.with_user(self.manager), 'recovery')
        self.assertTrue(job)
        self.assertEqual(job.state, 'pending')

    def test_p4_resolved_route_alert_is_completed(self):
        j = self.sync(self.route()[0])
        self.assertTrue(j.activity_ids)
        self.env['gt.transit.route.policy'].with_user(self.manager).create({'name': 'Configured after warning',
            'company_id': self.a.id, 'source_warehouse_id': self.wa.id, 'destination_warehouse_id': self.w2.id,
            'transit_location_id': self.company_transit.id, 'duration_hours': 48, 'warning_hours': 12})
        j.action_refresh()
        self.assertFalse(j.activity_ids)
        delivered = self.env['gt.transit.notice'].search([('company_id', '=', self.a.id), ('record_id', '=', j.id),
            ('event', '=', 'missing_route_configuration')])
        self.assertTrue(delivered)
        self.assertFalse(delivered.activity_id.active)

    def test_p4_recovered_work_closes_failure_alert(self):
        d, r = self.route()
        job = self.request(d)
        with patch.object(type(self.service.env['gt.transit.engine']), '_sync_moves', side_effect=ValidationError('controlled')):
            self.process()
        self.assertEqual(job.state, 'failed')
        self.assertTrue(self.cfg.activity_ids)
        job.action_retry()
        self.process()
        self.assertEqual(job.state, 'completed')
        self.assertFalse(self.cfg.activity_ids)

    def ambiguous_routes(self):
        first, planned = self.route()
        second, planned2 = self.route()
        shared = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 50)
        shared.move_orig_ids = first | second
        return first, second

    def test_p4_historical_excludes_previously_unmatched(self):
        first, second = self.ambiguous_routes()
        j = self.sync(first)
        self.assertEqual(j.physical_status, 'unmatched')
        wizard = self.wizard(include_unmatched=False)
        wizard.action_preview()
        self.assertIn('Eligible: 0;', wizard.preview)

    def test_p4_historical_counts_unique_related_journeys(self):
        first, second = self.ambiguous_routes()
        action = self.wizard().action_execute()
        run = self.env['gt.transit.sync.run'].with_user(self.manager).browse(action['res_id'])
        self.process()
        run.action_continue()
        self.assertEqual(run.candidate_count, 2)
        self.assertEqual(run.processed_count, 2)
        self.assertEqual(run.created_count, 2)
        self.assertEqual(run.unchanged_count, 0)
        self.assertEqual(run.unmatched_count, 2)
        self.assertEqual(len(run.result_ids), 2)
        self.assertFalse(run.counter_warning)

    def test_p4_new_cycle_uses_current_retry_policy(self):
        d, r = self.route()
        self.sync(d)
        self.cfg.write({'max_attempts': 1})
        job = self.request(d)
        self.assertEqual(job.max_attempts, 1)
        with patch.object(type(self.service.env['gt.transit.engine']), '_sync_moves', side_effect=RuntimeError('controlled')):
            self.process()
        self.assertEqual(job.state, 'failed')
        self.cfg.write({'max_attempts': 2})
        job.action_retry()
        self.assertEqual(job.max_attempts, 2)

    def test_p4_24_35_historical_unmatched_business_result(self):
        d = self.completed_move(self.product, self.wa.lot_stock_id, self.company_transit, 10)
        wizard = self.wizard(destination_warehouse_id=False)
        wizard.action_execute()
        self.process()
        job = self.jobs.search([('source_id', '=', d.id)])
        self.assertEqual(job.state, 'completed')
        self.assertEqual(job.outcome, 'unmatched')
        self.assertEqual(job.reconciliation_id.physical_status, 'unmatched')

    def test_p4_27_historical_completed_no_obsolete_activities(self):
        d, r = self.route(received=100)
        self.wizard().action_execute()
        before = self.env['mail.activity'].search_count([])
        self.process()
        self.assertEqual(self.env['mail.activity'].search_count([]), before)


class TestPhase4Approval(TransitCase):
    isolated_company = True
    route = TestPhase3.route
    sync = TestPhase3.sync
    case = TestPhase3.case
    evidence = TestPhase3.evidence
    prepare = TestPhase3.prepare

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.reviewer = new_test_user(cls.env, login='p4_independent_reviewer', groups='gt_stock_transit_reconciliation.group_manager',
            company_id=cls.a.id, company_ids=[(6, 0, cls.a.ids)])
        cls.policy = cls.env['gt.transit.route.policy'].with_user(cls.manager).create({'name': 'P4 review route',
            'company_id': cls.a.id, 'source_warehouse_id': cls.wa.id, 'destination_warehouse_id': cls.w2.id,
            'transit_location_id': cls.company_transit.id, 'duration_hours': 48, 'warning_hours': 12, 'responsible_id': cls.user.id})
        cls.reason = cls.env['gt.transit.reason'].with_user(cls.manager).create({'name': 'P4 evidence reason', 'code': 'P4_EVIDENCE', 'evidence_required': True})
        cls.product.with_company(cls.a).standard_price = 25

    def test_p4_23_46_64_approved_loss_and_late_receipt(self):
        j, d, r = self.route(quantity=100, received=80)
        case = self.prepare(self.case(journey=j, quantity=20), quantity=20)
        case.action_submit_resolution()
        case.with_user(self.reviewer).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        approval = case.current_proposal_id
        self.assertEqual(j.line_ids.outstanding, 20)
        self.assertEqual(j.exposure_ids.filtered('current').value, 500)
        wizard = self.env['gt.transit.sync.wizard'].with_user(self.manager).create({'company_id': self.a.id,
            'date_from': d.date - timedelta(days=1), 'date_to': d.date + timedelta(days=1)})
        wizard.action_execute()
        cfg = self.env['gt.transit.automation.config'].with_user(self.manager).create({'company_id': self.a.id, 'enabled': True})
        self.env['gt.transit.automation'].with_user(self.manager)._process(cfg)
        self.assertEqual(approval.validity, 'current')
        self.assertEqual(j.exposure_ids.filtered('current').value, 500)
        receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 20)
        receipt.move_orig_ids = d
        j.action_refresh()
        self.assertEqual(j.exposure_ids.filtered('current').value, 0)
        self.assertEqual(case.status, 'reopened')
        self.assertTrue(approval.exists())

    def test_p4_65_damage_not_added_to_exposure(self):
        j, d, r = self.route(quantity=100, received=100)
        self.env['gt.transit.discrepancy'].with_user(self.manager).create({'reconciliation_id': j.id,
            'line_id': j.line_ids.id, 'discrepancy_type': 'damage', 'quantity': 5,
            'uom_id': self.product.uom_id.id, 'responsible_id': self.user.id,
            'damage_location': 'destination', 'discovery_date': fields.Date.today(), 'description': 'Five damaged received units.'})
        j.action_refresh()
        self.assertEqual(j.exposure_ids.filtered('current').value, 0)
