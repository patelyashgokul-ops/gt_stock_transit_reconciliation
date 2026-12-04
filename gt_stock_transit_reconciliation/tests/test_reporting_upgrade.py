"""Reporting backfills must preserve existing physical facts and authorship."""
import importlib.util
from datetime import timedelta
from pathlib import Path
from .common import TransitCase
from .test_phase4 import TestPhase4


class TestReportingUpgrade(TransitCase):
    isolated_company = True
    route = TestPhase4.route

    def migration(self, stage):
        path = Path(__file__).resolve().parents[1] / 'migrations/20.0.5.0.0' / (stage + '-10-reporting-metadata.py')
        spec = importlib.util.spec_from_file_location('transit_p5_' + stage, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.migrate

    def line(self):
        dispatch, _receipt = self.route(received=70)
        journey = self.env['gt.transit.engine'].with_user(self.manager)._sync_moves(dispatch)
        self.env.flush_all()
        return journey.line_ids

    def test_reporting_backfill_preserves_original_authorship(self):
        line = self.line()
        # Stored-field recomputation can leave another environment's cached
        # metadata stale. The migration protects persisted source authorship.
        self.cr.execute('SELECT write_uid,write_date FROM gt_transit_reconciliation_line WHERE id=%s', [line.id])
        original_uid, original_date = self.cr.fetchone()
        self.migration('pre')(self.cr, '20.0.4.0.0')
        replacement_uid = self.manager.id if original_uid != self.manager.id else self.outsider.id
        self.cr.execute('UPDATE gt_transit_reconciliation_line SET write_uid=%s,write_date=%s WHERE id=%s',
                        [replacement_uid, original_date + timedelta(minutes=1), line.id])
        self.cr.execute('SELECT write_uid FROM gt_transit_reconciliation_line WHERE id=%s', [line.id])
        self.assertNotEqual(self.cr.fetchone()[0], original_uid)
        self.migration('post')(self.cr, '20.0.4.0.0')
        line.invalidate_recordset()
        self.assertEqual(line.write_uid.id, original_uid)
        self.assertEqual(line.write_date, original_date)
        self.assertEqual(line.outstanding, 30)

    def test_reporting_migration_refuses_changed_physical_facts(self):
        line = self.line()
        self.migration('pre')(self.cr, '20.0.4.0.0')
        self.cr.execute('UPDATE gt_transit_reconciliation_line SET gross_dispatched=gross_dispatched+1 WHERE id=%s', [line.id])
        with self.assertRaisesRegex(RuntimeError, 'Protected transit line facts changed'):
            self.migration('post')(self.cr, '20.0.4.0.0')
