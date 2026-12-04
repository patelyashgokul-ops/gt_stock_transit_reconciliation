"""Bounded, explicitly invoked interfaces for Phase 4. No scheduler or scan."""
from odoo import models
from odoo.exceptions import AccessError
from odoo.exceptions import ValidationError


class Batch(models.AbstractModel):
    _name = 'gt.transit.batch'
    _description = 'Authorized transit batch integration'

    def _page(self, company, limit, after_id):
        self.env['gt.transit.engine']._authorize(company)
        if not isinstance(limit, int) or not 1 <= limit <= 100 or not isinstance(after_id, int) or after_id < 0:
            raise ValidationError('Use an ID cursor and a batch size from 1 to 100.')
        return [('company_id', '=', company.id), ('id', '>', after_id)]

    def _refresh_selected(self, journeys):
        if len(journeys) > 100:
            raise ValidationError('Refresh at most 100 selected journeys per transaction.')
        journeys.check_access('read')
        for journey in journeys.sorted(lambda j: (j.company_id.id, j.id)):
            journey.action_refresh()
        return journeys

    def _aging_candidates(self, company, limit=100, after_id=0):
        return self.env['gt.transit.reconciliation'].search(self._page(company, limit, after_id) + [
            ('physical_status', 'not in', ['matched', 'cancelled_before_dispatch', 'pending_dispatch'])], order='id', limit=limit)

    def _eligible_overdue(self, company, limit=100, after_id=0):
        """Snapshot selector: refresh candidate pages before using as an alert source."""
        return self.env['gt.transit.reconciliation'].search(self._page(company, limit, after_id) + [
            ('deadline_status', 'in', ['overdue', 'possibly_overdue'])], order='id', limit=limit)

    def _detected_findings(self, company, limit=100, after_id=0):
        return self.env['gt.transit.finding'].search(self._page(company, limit, after_id) + [
            ('active', '=', True), ('severity', 'in', ['difference', 'uncertain'])], order='id', limit=limit)

    def _financial_inputs(self, journey):
        journey.ensure_one()
        self.env['gt.transit.engine']._authorize(journey.company_id, journey)
        return {'company_id': journey.company_id.id, 'source_revision': journey.source_revision,
            'lines': [{'line_id': line.id, 'product_id': line.product_id.id,
                       'reference_uom_id': line.uom_id.id, 'physical_outstanding': line.outstanding}
                      for line in journey.line_ids]}

    def get_operational_summary(self, company_ids):
        """Public, non-financial snapshot definitions shared with Phase 5 drilldowns."""
        result = []
        for company in self.env['res.company'].browse(company_ids).exists():
            self.env['gt.transit.engine']._authorize_read(company, self.env['stock.move'])
            domain = [('company_id', '=', company.id)]
            journey = self.env['gt.transit.reconciliation']
            cases = self.env['gt.transit.discrepancy']
            result.append({'company_id': company.id,
                'total': journey.search_count(domain),
                'physical_status': {key: count for key, count in journey._read_group(domain, ['physical_status'], ['__count'])},
                'deadline_status': {key or 'unknown': count for key, count in journey._read_group(domain, ['deadline_status'], ['__count'])},
                'aging_bucket': {key or 'unknown': count for key, count in journey._read_group(domain, ['aging_bucket'], ['__count'])},
                'case_status': {key: count for key, count in cases._read_group(domain, ['status'], ['__count'])},
                'case_category': {key: count for key, count in cases._read_group(domain, ['discrepancy_type'], ['__count'])},
                'investigator_workload': {user.id or False: count for user, count in cases._read_group(domain + [('status', '!=', 'resolved')], ['responsible_id'], ['__count'])},
                'routes': [(source.id, dest.id, count) for source, dest, count in journey._read_group(domain, ['source_warehouse_id', 'destination_warehouse_id'], ['__count'])],
                'oldest_aging_snapshot': journey._read_group(domain, [], ['aging_calculated_at:min'])[0][0],
                'latest_successful_refresh': journey._read_group(domain, [], ['last_successful_refresh:max'])[0][0],
                'pending_work_count': self.env['gt.transit.sync.job'].sudo().search_count(domain + [('state', 'in', ['pending', 'processing', 'retry_scheduled'])]),
                'failed_work_count': self.env['gt.transit.sync.job'].sudo().search_count(domain + [('state', '=', 'failed')]),
                'warning_count': journey.search_count(domain + ['|', ('sync_warning', '!=', False), ('aging_warning', '!=', False)]),
                'domain': domain})
        return result
