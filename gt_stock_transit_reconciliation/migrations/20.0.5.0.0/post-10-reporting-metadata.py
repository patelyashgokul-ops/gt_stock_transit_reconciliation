"""Restore only original audit metadata; never restore or alter physical facts."""
from odoo import api, SUPERUSER_ID

IGNORED = ['write_uid', 'write_date', 'dashboard_active', 'category_id',
           'source_warehouse_id', 'destination_warehouse_id', 'physical_status',
           'deadline_status', 'aging_bucket', 'responsible_id']


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    env.flush_all()
    cr.execute('''SELECT count(*) FROM gt_transit_p5_source_metadata saved
        FULL JOIN gt_transit_reconciliation_line source ON source.id = saved.id
        WHERE saved.id IS NULL OR source.id IS NULL
           OR (to_jsonb(source) - %s::text[]) IS DISTINCT FROM saved.facts''', [IGNORED])
    if cr.fetchone()[0]:
        raise RuntimeError('Protected transit line facts changed during reporting-field initialization.')
    cr.execute('''UPDATE gt_transit_reconciliation_line source
        SET write_uid = saved.write_uid, write_date = saved.write_date
        FROM gt_transit_p5_source_metadata saved WHERE source.id = saved.id''')
    env['gt.transit.reconciliation.line'].invalidate_model(['write_uid', 'write_date'])
    cr.execute('DROP TABLE gt_transit_p5_source_metadata')
