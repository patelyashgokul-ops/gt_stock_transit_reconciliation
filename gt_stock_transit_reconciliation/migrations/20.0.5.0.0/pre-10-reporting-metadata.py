"""Preserve source authorship while Odoo initializes stored reporting fields."""

IGNORED = ['write_uid', 'write_date', 'dashboard_active', 'category_id',
           'source_warehouse_id', 'destination_warehouse_id', 'physical_status',
           'deadline_status', 'aging_bucket', 'responsible_id']


def migrate(cr, version):
    cr.execute('''CREATE TEMP TABLE gt_transit_p5_source_metadata ON COMMIT DROP AS
        SELECT id, write_uid, write_date, to_jsonb(source) - %s::text[] AS facts
        FROM gt_transit_reconciliation_line source''', [IGNORED])
