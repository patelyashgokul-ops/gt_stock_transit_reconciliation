"""Phase 5 uses validated stock moves and the established isolated fixtures."""
from datetime import timedelta
from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from lxml import etree
from .common import TransitCase
from .test_phase4 import TestPhase4
from .test_phase3 import TestPhase3


class TestDashboard(TransitCase):
    isolated_company = True
    route = TestPhase4.route
    evidence = TestPhase3.evidence

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user.group_ids |= cls.env.ref('base.group_allow_export')
        cls.product.with_company(cls.a).standard_price = 20
        cls.dashboard = cls.env['gt.transit.dashboard.service'].with_user(cls.manager)
        cls.normal_dashboard = cls.dashboard.with_user(cls.user)

    def sync_route(self, dispatched=100, received=70):
        d, r = self.route(dispatched, received)
        journey = self.env['gt.transit.engine'].with_user(self.manager)._sync_moves(d)
        return journey, d, r

    def test_p5_02_12_13_18_29_partial_and_drilldown(self):
        journey, d, r = self.sync_route()
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        self.assertEqual(result['kpis']['active'], 1)
        self.assertEqual(result['kpis']['partial'], 1)
        self.assertEqual(result['financial'][0]['known_value'], 600)
        for metric, count in result['kpis'].items():
            action = self.dashboard.get_action(metric, result['filters'])
            self.assertEqual(self.env[action['res_model']].with_user(self.manager).search_count(action['domain']), count, metric)

    def test_p5_03_empty_scope(self):
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        self.assertEqual(result['kpis']['total'], 0)

    def test_release_completed_utc_column_ignores_viewer_timezone(self):
        journey, _dispatch, _receipt = self.sync_route()
        service = self.env['ir.actions.report'].with_user(self.manager)
        columns = []
        for timezone in ('UTC', 'Asia/Calcutta'):
            content, _kind = service.with_context(tz=timezone)._render_qweb_html(
                'gt_stock_transit_reconciliation.action_statement_report', journey.ids)
            document = etree.HTML(content)
            cells = document.xpath('//h3[normalize-space()="Actual movement dates"]/following-sibling::table[1]//tbody/tr/td[3]')
            columns.append([''.join(cell.itertext()).strip() for cell in cells])
        self.assertEqual(len(columns[0]), 2)
        self.assertEqual(columns[0], columns[1])
        self.assertFalse(result['attention'])
        self.assertEqual(sum(b['count'] for b in result['aging']), 0)

    def test_p5_04_05_06_11_filters(self):
        journey, d, r = self.sync_route()
        for filters in ({'company_id': self.a.id}, {'source_warehouse_id': self.wa.id},
                        {'destination_warehouse_id': self.w2.id}, {'product_id': self.product.id}, {'category_id': self.product.categ_id.id}):
            action = self.dashboard.get_action('total', filters)
            self.assertIn(journey, self.env[action['res_model']].search(action['domain']))
        self.assertEqual(self.dashboard.get_dashboard({'source_warehouse_id': self.w2.id})['kpis']['total'], 0)

    def test_p5_07_08_dispatch_cohort_includes_later_receipt(self):
        journey, d, r = self.sync_route()
        old = fields.Datetime.now() - timedelta(days=10)
        d.date = old
        self.env['gt.transit.engine'].with_user(self.manager)._sync_moves(d)
        date = fields.Date.to_string(old.date())
        result = self.dashboard.get_dashboard({'date_from': date, 'date_to': date, 'product_id': self.product.id})
        self.assertEqual(result['kpis']['partial'], 1)
        self.assertEqual(result['financial'][0]['known_value'], 600)

    def test_p5_09_10_invalid_company_and_filters(self):
        for value in (self.b.id, -1, '1', True, [self.a.id]):
            with self.assertRaises(AccessError):
                self.dashboard.get_dashboard({'company_id': value})
        for filters in ({'unknown': 1}, {'physical_status': 'fake'}, {'date_from': 'yesterday'},
                        {'date_from': '2026-12-04', 'date_to': '2026-01-01'}, {'product_id': -1}, {'transit_location_id': self.wa.lot_stock_id.id}):
            with self.assertRaises(ValidationError):
                self.dashboard.get_dashboard(filters)
        with self.assertRaises(AccessError):
            self.dashboard.get_dashboard({'transit_location_id': self.company_b_transit.id})

    def test_p5_14_matched_and_exposure_zero(self):
        journey, d, r = self.sync_route(received=100)
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        self.assertEqual(result['kpis']['matched'], 1)
        self.assertEqual(result['kpis']['active'], 0)
        self.assertEqual(result['financial'][0]['known_value'], 0)
        self.assertEqual(result['routes'][0]['excluded'], 1)

    def test_p5_20_21_22_aging_partition(self):
        journey, d, r = self.sync_route()
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        self.assertEqual(sum(b['count'] for b in result['aging']), result['kpis']['active'])
        for bucket in result['aging']:
            action = self.dashboard.get_action('aging', result['filters'], key=bucket['key'])
            self.assertEqual(self.env[action['res_model']].search_count(action['domain']), bucket['count'])

    def test_p5_23_25_route_zero_denominator(self):
        self.sync_route()
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        self.assertEqual(result['routes'][0]['active'], 1)
        self.assertIsNone(result['routes'][0]['on_time_rate'])

    def test_p5_15_16_24_30_overdue_and_completion(self):
        self.env['gt.transit.route.policy'].with_user(self.manager).create({'name': '48 hours', 'company_id': self.a.id,
            'source_warehouse_id': self.wa.id, 'destination_warehouse_id': self.w2.id, 'transit_location_id': self.company_transit.id,
            'duration_hours': 48, 'warning_hours': 12, 'responsible_id': self.user.id, 'auto_create_cases': True})
        journey, d, r = self.sync_route(received=60)
        d.date = fields.Datetime.now() - timedelta(days=5)
        # Commitments deliberately preserve captured policy; reference time is advanced by the aging service.
        journey.with_user(self.manager)._refresh_aging(fields.Datetime.now() + timedelta(days=6))
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        self.assertEqual(result['kpis']['overdue'], 1)
        self.assertEqual(result['kpis']['possibly_overdue'], 0)
        self.assertEqual(result['financial'][0]['known_overdue_value'], 800)
        self.assertEqual(result['financial'][0]['known_value'], 800)
        action = self.dashboard.get_action('financial_overdue', {'product_id': self.product.id})
        rows = self.env[action['res_model']].with_user(self.manager).search(action['domain'])
        self.assertEqual(sum(rows.mapped('definitely_overdue_value')), 800)
        completed, _, _ = self.sync_route(received=100)
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        self.assertEqual(result['routes'][0]['on_time'], 1)
        self.assertEqual(result['routes'][0]['on_time_rate'], 100)

    def test_p5_17_26_32_50_51_case_proposals_and_reopening(self):
        journey, d, r = self.sync_route()
        case = self.env['gt.transit.discrepancy'].with_user(self.manager).create({'reconciliation_id': journey.id,
            'line_id': journey.line_ids.id, 'discrepancy_type': 'shortage', 'quantity': 30,
            'uom_id': self.product.uom_id.id, 'responsible_id': self.user.id, 'description': 'Synthetic shortage investigation'})
        self.reason = self.env['gt.transit.reason'].with_user(self.manager).create({'name': 'Evidence review', 'code': 'P5_REVIEW', 'evidence_required': True})
        case = TestPhase3.prepare(self, case, quantity=30)
        case.action_submit_resolution()
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        self.assertEqual(result['kpis']['pending'], 1)
        self.assertEqual(sum(c['count'] for c in result['categories']), 1)
        case.with_user(self.manager).action_approve_resolution(proposal_id=case.current_proposal_id.id, revision=case.case_revision)
        self.assertEqual(self.dashboard.get_dashboard({'product_id': self.product.id})['financial'][0]['known_value'], 600)
        case.with_user(self.manager).review_explanation = 'A further physical investigation is necessary.'
        case.with_user(self.manager).action_reopen_case()
        html, kind = self.env['ir.actions.report'].with_user(self.user)._render_qweb_html('gt_stock_transit_reconciliation.action_case_report', case.ids)
        self.assertIn(b'Historical submitted proposals', html)
        self.assertIn(b'Further review is required', html)
        self.assertIn(b'superseded', html)

    def test_p5_37_38_snapshot_freshness_not_healthy_before_sync(self):
        result = self.dashboard.get_dashboard()
        self.assertTrue(result['stale'])
        self.assertEqual(result['health']['state'], 'no_sync')

    def test_p5_empty_cohort_keeps_company_health_scope(self):
        self.sync_route()
        result = self.dashboard.get_dashboard({'product_id': self.lot_product.id})
        self.assertFalse(result['stale'])
        self.assertTrue(result['health']['last_success'])
        self.assertNotEqual(result['health']['state'], 'no_sync')

    def test_p5_47_quantity_aggregators_disabled(self):
        for model, names in [('gt.transit.reconciliation.line', ['gross_dispatched', 'gross_received']),
                             ('gt.transit.discrepancy', ['quantity', 'original_quantity', 'approved_quantity'])]:
            for name in names:
                self.assertFalse(self.env[model]._fields[name].aggregator)

    def test_p5_28_attention_priority_from_real_movements(self):
        self.env['gt.transit.route.policy'].with_user(self.manager).create({'name': 'Attention route', 'company_id': self.a.id,
            'source_warehouse_id': self.wa.id, 'destination_warehouse_id': self.w2.id, 'transit_location_id': self.company_transit.id,
            'duration_hours': 48, 'responsible_id': self.user.id})
        overdue, _, _ = self.sync_route()
        overdue.with_user(self.manager)._refresh_aging(fields.Datetime.now() + timedelta(days=5))
        fresh, _, _ = self.sync_route()
        orphan_receipt = self.completed_move(self.product, self.company_transit, self.w2.lot_stock_id, 10)
        orphan = self.env['gt.transit.engine'].with_user(self.manager)._sync_moves(orphan_receipt)
        self.assertEqual(orphan.physical_status, 'unmatched')
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        ids = [row['id'] for row in result['attention']]
        self.assertEqual(ids[:3], [orphan.id, overdue.id, fresh.id])

    def test_p5_31_missing_cost(self):
        self.product.with_company(self.a).standard_price = 0
        self.sync_route()
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        self.assertEqual(result['financial'][0]['missing_cost_count'], 1)
        self.assertEqual(result['kpis']['active'], 1)
        action = self.dashboard.get_action('financial_missing', {'product_id': self.product.id})
        self.assertEqual(self.env[action['res_model']].with_user(self.manager).search_count(action['domain']), 1)

    def test_p5_31_missing_legacy_snapshot_warns_without_fabricated_value(self):
        journey, _, _ = self.sync_route()
        journey.exposure_ids.filtered('current').sudo().write({'current': False})
        result = self.dashboard.get_dashboard({'product_id': self.product.id})
        self.assertEqual(result['financial_coverage']['missing_snapshot_lines'], 1)
        self.assertEqual(result['financial'][0]['known_value'], 0)
        self.assertEqual(result['kpis']['active'], 1)
        self.assertEqual(result['routes'][0]['missing_exposure_snapshots'], 1)
        normal = self.normal_dashboard.get_dashboard({'product_id': self.product.id})
        self.assertNotIn('financial_coverage', normal)
        self.assertNotIn('exposure_snapshot_ids', self.env['gt.transit.reconciliation.line'].with_user(self.user).fields_get())

    def test_p5_34_35_36_no_financial_bypass(self):
        self.sync_route()
        result = self.normal_dashboard.get_dashboard({'product_id': self.product.id})
        self.assertNotIn('financial', result)
        self.assertNotIn('synchronization', result)
        self.assertFalse(result['capabilities']['financial'])
        for operation in ('financial', 'financial_overdue', 'financial_missing'):
            with self.assertRaises(AccessError):
                self.normal_dashboard.get_action(operation)
        with self.assertRaises(AccessError):
            self.env['gt.transit.exposure'].with_user(self.user).get_totals([self.a.id])

    def test_p5_39_unauthorized_service(self):
        with self.assertRaises(AccessError):
            self.dashboard.with_user(self.outsider).get_dashboard()

    def test_p5_19_70_no_cached_scope_leak(self):
        self.sync_route()
        self.assertEqual(self.dashboard.get_dashboard({'product_id': self.product.id})['kpis']['active'], 1)
        self.assertEqual(self.dashboard.get_dashboard({'product_id': self.lot_product.id})['kpis']['active'], 0)
        self.assertEqual(self.normal_dashboard.get_dashboard({'product_id': self.product.id})['kpis']['active'], 1)

    def test_p5_action_allowlist(self):
        for operation in ('unlink', 'sudo', '__dict__'):
            with self.assertRaises(ValidationError):
                self.dashboard.get_action(operation)

    def test_p5_48_58_statement_html(self):
        journey, d, r = self.sync_route()
        html, kind = self.env['ir.actions.report'].with_user(self.user)._render_qweb_html('gt_stock_transit_reconciliation.action_statement_report', journey.ids)
        self.assertEqual(kind, 'html')
        self.assertIn(b'Stock Transit Reconciliation Statement', html)
        self.assertNotIn(b'Known outstanding', html)
        self.assertEqual(journey.line_ids.outstanding, 30)
        action = journey.with_user(self.manager).action_print_financial_statement()
        self.assertTrue(action['context']['include_financial'])
        self.assertFalse(action.get('data'))
        with self.assertRaises(AccessError):
            journey.with_user(self.user).action_print_financial_statement()

    def test_p5_53_54_55_report_security(self):
        journey, d, r = self.sync_route()
        report = self.env['ir.actions.report']
        with self.assertRaises(AccessError):
            report.with_user(self.outsider)._render_qweb_html('gt_stock_transit_reconciliation.action_statement_report', journey.ids)
        with self.assertRaises(AccessError):
            report.with_user(self.user)._render_qweb_html('gt_stock_transit_reconciliation.action_statement_report', journey.ids, data={'include_financial': True})
        other = self.env['gt.transit.reconciliation'].sudo().create({'name': 'Other', 'company_id': self.b.id, 'identity_key': 'other', 'transit_location_id': self.company_b_transit.id})
        with self.assertRaises(AccessError):
            report.with_user(self.manager)._render_qweb_html('gt_stock_transit_reconciliation.action_statement_report', other.ids)

    def test_p5_52_59_60_summary(self):
        self.sync_route()
        wizard = self.env['gt.transit.report.wizard'].with_user(self.manager).create({'company_id': self.a.id, 'product_id': self.product.id, 'include_financial': True})
        html, kind = self.env['ir.actions.report'].with_user(self.manager)._render_qweb_html('gt_stock_transit_reconciliation.action_summary_report', wizard.ids)
        self.assertIn(b'600', html)
        self.assertIn(self.a.currency_id.name.encode(), html)
        self.assertIn(b'Incomplete estimate warning', html)

    def test_p5_56_no_report_attachment_cache(self):
        for xmlid in ('action_statement_report', 'action_case_report', 'action_summary_report'):
            action = self.env.ref('gt_stock_transit_reconciliation.' + xmlid)
            self.assertFalse(action.attachment_use)
            self.assertFalse(action.attachment)

    def test_p5_57_export_security(self):
        self.sync_route()
        with self.assertRaises(AccessError):
            self.env['gt.transit.exposure'].with_user(self.user).search([]).export_data(['value'])
        fields_list = self.env['gt.transit.reconciliation'].with_user(self.user).fields_get()
        self.assertNotIn('exposure_ids', fields_list)

    def test_p5_44_61_62_63_read_only(self):
        journey, d, r = self.sync_route()
        self.env.flush_all()
        def snapshots():
            result = {}
            for table in ('stock_move', 'stock_move_line', 'stock_quant', 'stock_picking', 'stock_scrap', 'account_move', 'account_move_line'):
                self.env.cr.execute('SELECT to_regclass(%s)', [table])
                if self.env.cr.fetchone()[0]:
                    self.env.cr.execute('SELECT md5(coalesce(string_agg(row_to_json(t)::text, \'\' ORDER BY id), \'\')) FROM ' + table + ' t')
                    result[table] = self.env.cr.fetchone()[0]
            return result
        before = snapshots()
        self.dashboard.get_dashboard()
        self.normal_dashboard.get_dashboard()
        self.env['ir.actions.report'].with_user(self.manager)._render_qweb_html('gt_stock_transit_reconciliation.action_statement_report', journey.ids, data={'include_financial': True})
        journey.with_user(self.user).export_data(['name', 'physical_status'])
        self.env.flush_all()
        self.assertEqual(before, snapshots())
