"""Dispatch completion range selects journeys; related receipts are never date-truncated."""
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError


class HistoricalWizard(models.TransientModel):
    _name = 'gt.transit.sync.wizard'
    _description = 'Historical current reconciliation (not an as-of valuation)'
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    source_warehouse_id = fields.Many2one('stock.warehouse')
    destination_warehouse_id = fields.Many2one('stock.warehouse')
    transit_location_id = fields.Many2one('stock.location')
    date_from = fields.Datetime(required=True)
    date_to = fields.Datetime(required=True, default=fields.Datetime.now)
    statuses = fields.Selection([('done', 'Completed dispatches'), ('both', 'Completed and cancelled dispatches')], default='done', required=True)
    include_unmatched = fields.Boolean(default=True)
    refresh_existing = fields.Boolean(default=True)
    batch_size = fields.Integer(default=25)
    preview = fields.Text(readonly=True)
    preview_at = fields.Datetime(readonly=True)

    def _filters(self):
        self.ensure_one()
        engine = self.env['gt.transit.engine']
        engine._authorize(self.company_id)
        if not self.date_from or not self.date_to or self.date_from > self.date_to:
            raise ValidationError('Select a valid dispatch completion date range.')
        if not 1 <= self.batch_size <= 100:
            raise ValidationError('Batch size must be 1 to 100.')
        for warehouse in self.source_warehouse_id | self.destination_warehouse_id:
            warehouse.check_access('read')
            if warehouse.company_id != self.company_id:
                raise ValidationError('Warehouse must belong to the selected company.')
        if self.source_warehouse_id and self.source_warehouse_id == self.destination_warehouse_id:
            raise ValidationError('Select different warehouses.')
        location = self.transit_location_id
        location.check_access('read')
        if location and (location.usage != 'transit' or location.company_id not in (self.company_id, self.env['res.company'])):
            raise ValidationError('Select an eligible same-company or shared transit location.')
        return {'company_id': self.company_id.id, 'source_warehouse_id': self.source_warehouse_id.id,
            'destination_warehouse_id': self.destination_warehouse_id.id, 'transit_location_id': location.id,
            'date_from': fields.Datetime.to_string(self.date_from), 'date_to': fields.Datetime.to_string(self.date_to),
            'statuses': self.statuses, 'include_unmatched': self.include_unmatched, 'refresh_existing': self.refresh_existing}

    def action_preview(self):
        filters = self._filters()
        run = self.env['gt.transit.sync.run']
        moves = self.env['stock.move'].search(run._domain(filters), order='id', limit=201)
        candidates, unmatched = 0, 0
        existing_ids, new_anchors = set(), set()
        for move in moves[:200]:
            if not run._eligible(move, filters):
                continue
            candidates += 1
            journey = run._existing(move)
            existing_ids.update(journey.ids)
            if not journey:
                new_anchors.add(self.env['gt.transit.engine']._anchor(move))
            unmatched += not bool(self.env['gt.transit.engine']._route(move, self.env['gt.transit.engine']._graph(move, self.company_id))[1])
        label = 'Partial count: first 200 source records' if len(moves) > 200 else 'Exact eligible count at preview time'
        self.write({'preview_at': fields.Datetime.now(), 'preview':
            f'{self.company_id.display_name}\nDispatch completion: {self.date_from} to {self.date_to}\n'
            f'Route: {self.source_warehouse_id.display_name or "All"} → {self.destination_warehouse_id.display_name or "All"}\n'
            f'{label}\nEligible: {candidates}; existing: {len(existing_ids)}; potential new: {len(new_anchors)}; potential unmatched: {unmatched}\n'
            'Current reconciliation includes attributable receipts outside this range. No historical as-of reconstruction. '
            'Completed historical journeys do not receive obsolete overdue reminders. Revalidated at execution.'})
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id, 'view_mode': 'form', 'target': 'new'}

    def action_execute(self):
        filters = self._filters()
        run = self.env['gt.transit.sync.run']
        last = self.env['stock.move'].search(run._domain(filters), order='id desc', limit=1)
        record = run.sudo().with_context({}).create({'company_id': self.company_id.id, 'requested_by': self.env.uid,
            'filters': filters, 'batch_size': self.batch_size, 'ceiling_id': last.id or 0,
            'started_at': fields.Datetime.now()}).with_env(self.env)
        record._advance()
        return {'type': 'ir.actions.act_window', 'res_model': record._name, 'res_id': record.id, 'view_mode': 'form'}


class HistoricalRun(models.Model):
    _name = 'gt.transit.sync.run'
    _description = 'Protected historical synchronization request'
    _inherit = 'gt.transit.protected'
    _order = 'id desc'
    company_id = fields.Many2one('res.company', required=True, index=True)
    requested_by = fields.Many2one('res.users', required=True)
    filters = fields.Json(required=True)
    batch_size = fields.Integer(required=True)
    cursor_id = fields.Integer(default=0)
    ceiling_id = fields.Integer(required=True)
    scan_complete = fields.Boolean()
    started_at = fields.Datetime(required=True)
    completed_at = fields.Datetime()
    state = fields.Selection([('processing', 'Processing'), ('completed', 'Completed'), ('failed', 'Completed with failures')], default='processing', index=True)
    item_ids = fields.One2many('gt.transit.sync.run.item', 'run_id')
    candidate_count = fields.Integer(compute='_counts')
    processed_count = fields.Integer(compute='_counts')
    created_count = fields.Integer(compute='_counts')
    updated_count = fields.Integer(compute='_counts')
    unchanged_count = fields.Integer(compute='_counts')
    unmatched_count = fields.Integer(compute='_counts')
    failed_count = fields.Integer(compute='_counts')
    remaining_count = fields.Integer(compute='_counts')
    warning = fields.Text(default='Candidate count is partial until scanning completes. Uses current source facts, not historical as-of inventory. Automatic execution requires enabled company automation; managers may process registered work manually. No stock operations are created.')

    def _counts(self):
        counts = {}
        for run, result, count in self.env['gt.transit.sync.run.item']._read_group(
                [('run_id', 'in', self.ids)], ['run_id', 'result'], ['__count']):
            counts.setdefault(run.id, {})[result] = count
        for run in self:
            results = counts.get(run.id, {})
            run.candidate_count = sum(results.values())
            run.processed_count = sum(count for status, count in results.items() if status and status != 'failed')
            for key in ('created', 'updated', 'unchanged', 'unmatched', 'failed'):
                run[key + '_count'] = results.get(key, 0)
            run.remaining_count = results.get(False, 0)

    def _domain(self, filters):
        company = self.env['res.company'].browse(filters['company_id'])
        self.env['gt.transit.engine']._authorize(company)
        return [('company_id', '=', company.id), ('state', 'in', ['done', 'cancel'] if filters['statuses'] == 'both' else ['done']),
            ('location_id.usage', '=', 'internal'), ('location_dest_id.usage', '=', 'transit'),
            ('origin_returned_move_id', '=', False), ('date', '>=', filters['date_from']), ('date', '<=', filters['date_to'])]

    def _existing(self, move):
        return self.env['gt.transit.reconciliation'].search([('company_id', '=', move.company_id.id),
            ('identity_key', '=', self.env['gt.transit.engine']._anchor(move))], limit=1)

    def _eligible(self, move, filters):
        engine = self.env['gt.transit.engine']
        engine._authorize(move.company_id, move)
        if not engine._boundary(move) == 'dispatch':
            return False
        source, dest, transit = engine._route(move, engine._graph(move, move.company_id))
        if any(filters[k] and filters[k] != record.id for k, record in [('source_warehouse_id', source),
                ('destination_warehouse_id', dest), ('transit_location_id', transit)]):
            return False
        existing = self._existing(move)
        if existing and not filters['refresh_existing']:
            return False
        return filters['include_unmatched'] or bool(dest)

    def _advance(self):
        self.ensure_one()
        engine = self.env['gt.transit.engine']
        engine._authorize(self.company_id, self)
        engine._lock(self.company_id)
        self.invalidate_recordset()
        if self.filters['company_id'] != self.company_id.id or not 1 <= self.batch_size <= 100:
            raise ValidationError('Invalid historical request company or batch.')
        if not self.scan_complete:
            moves = self.env['stock.move'].search(self._domain(self.filters) + [
                ('id', '>', self.cursor_id), ('id', '<=', self.ceiling_id)], order='id', limit=self.batch_size)
            for move in moves:
                if not self._eligible(move, self.filters):
                    continue
                job = self.env['gt.transit.sync.job']._request(move, 'historical', requester=self.requested_by)
                self.env['gt.transit.sync.run.item'].sudo().with_context({}).create({
                    'run_id': self.id, 'company_id': self.company_id.id, 'job_id': job.id,
                    'generation': job.generation})
            self.sudo().write({'cursor_id': moves[-1].id if moves else self.cursor_id,
                'scan_complete': len(moves) < self.batch_size})
        # Completion is captured when the requested generation has actually succeeded.
        pending = self.env['gt.transit.sync.run.item'].search([('run_id', '=', self.id), ('result', '=', False)], limit=self.batch_size)
        for item in pending:
            job = item.job_id
            if job.completed_generation >= item.generation:
                item.sudo().write({'result': 'unmatched' if job.outcome == 'unmatched' else 'unchanged'})
            elif job.state in ('failed', 'cancelled'):
                item.sudo().write({'result': 'failed'})
        if self.scan_complete and not self.env['gt.transit.sync.run.item'].search_count([('run_id', '=', self.id), ('result', '=', False)], limit=1):
            failed = self.env['gt.transit.sync.run.item'].search_count([('run_id', '=', self.id), ('result', '=', 'failed')], limit=1)
            self.sudo().write({'state': 'failed' if failed else 'completed',
                'completed_at': fields.Datetime.now()})

    def _advance_company(self, cfg):
        cfg._authorize()
        runs = self.search([('company_id', '=', cfg.company_id.id), ('state', '=', 'processing')], order='id', limit=1)
        for run in runs:
            try:
                with self.env.cr.savepoint():
                    run._advance()
            except (AccessError, ValidationError) as exc:
                run.sudo().write({'state': 'failed', 'warning': type(exc).__name__ + ': historical scan requires manager correction.'})

    def action_continue(self):
        for run in self.sorted(lambda r: (r.company_id.id, r.id)):
            run._advance()
        return True


class HistoricalItem(models.Model):
    _name = 'gt.transit.sync.run.item'
    _description = 'Historical request source outcome'
    _inherit = 'gt.transit.protected'
    company_id = fields.Many2one('res.company', required=True, index=True)
    run_id = fields.Many2one('gt.transit.sync.run', required=True, ondelete='restrict', index=True)
    job_id = fields.Many2one('gt.transit.sync.job', required=True, ondelete='restrict', index=True)
    generation = fields.Integer(required=True)
    result = fields.Selection([(k, k.title()) for k in ['created', 'updated', 'unchanged', 'unmatched', 'failed']])
    _source_unique = models.Constraint('UNIQUE(run_id, job_id)', 'One source contribution per historical request.')
