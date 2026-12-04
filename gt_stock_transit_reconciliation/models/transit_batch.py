"""Bounded, explicitly invoked interfaces for Phase 4. No scheduler or scan."""
from odoo import models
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
