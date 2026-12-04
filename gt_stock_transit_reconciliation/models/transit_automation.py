"""Durable bounded polling. No stock model write override and no stock mutations."""
import logging
from datetime import timedelta
from psycopg2 import OperationalError, IntegrityError
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

_logger = logging.getLogger(__name__)
GROUP = 'gt_stock_transit_reconciliation.group_'


class Configuration(models.Model):
    _name = 'gt.transit.automation.config'
    _description = 'Company transit automation configuration'
    _check_company_auto = True

    name = fields.Char(default='Transit automation', required=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    enabled = fields.Boolean(string='Automatic synchronization')
    aging_enabled = fields.Boolean(default=True)
    overdue_enabled = fields.Boolean(default=True)
    activities_enabled = fields.Boolean(default=True)
    reminders_enabled = fields.Boolean(default=True)
    alert_enabled = fields.Boolean(default=True)
    investigator_id = fields.Many2one('res.users')
    reviewer_id = fields.Many2one('res.users')
    batch_size = fields.Integer(default=25)
    max_attempts = fields.Integer(default=3)
    retry_minutes = fields.Integer(default=15)
    retention_days = fields.Integer(default=90)
    reminder_days = fields.Integer(default=7)
    cost_refresh_hours = fields.Integer(default=24)
    initialized_at = fields.Datetime(readonly=True)
    discovery_at = fields.Datetime(readonly=True)
    discovery_id = fields.Integer(readonly=True)
    recovery_id = fields.Integer(readonly=True)
    recovery_journey_id = fields.Integer(readonly=True)
    aging_id = fields.Integer(readonly=True)
    cost_id = fields.Integer(readonly=True)
    reminder_id = fields.Integer(readonly=True)
    last_success_at = fields.Datetime(readonly=True)
    operational_warning = fields.Char(readonly=True)
    _company_unique = models.Constraint('UNIQUE(company_id)', 'One automation configuration per company.')

    def _authorize(self):
        for record in self:
            self.env['gt.transit.engine']._authorize(record.company_id, record)

    @api.constrains('company_id', 'batch_size', 'max_attempts', 'retry_minutes', 'retention_days',
                    'reminder_days', 'cost_refresh_hours', 'investigator_id', 'reviewer_id')
    def _validate(self):
        for cfg in self:
            if not (1 <= cfg.batch_size <= 100 and 1 <= cfg.max_attempts <= 10 and
                    0 <= cfg.retry_minutes <= 10080 and 1 <= cfg.retention_days <= 3650 and
                    1 <= cfg.reminder_days <= 365 and 1 <= cfg.cost_refresh_hours <= 8760):
                raise ValidationError('Use batch 1–100, attempts 1–10, retry 0–10080 minutes, retention 1–3650 days, reminder 1–365 days and cost refresh 1–8760 hours.')
            for user, group in [(cfg.investigator_id, 'user'), (cfg.reviewer_id, 'manager')]:
                if user and (not user.active or cfg.company_id not in user.company_ids or not user.has_group(GROUP + group)):
                    raise ValidationError('Recipients require current reconciliation access to this company.')

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self.env['gt.transit.engine']._authorize(self.env['res.company'].browse(vals.get('company_id') or self.env.company.id))
            vals.update(initialized_at=fields.Datetime.now(), discovery_at=fields.Datetime.now(), discovery_id=0)
        return super().create(vals_list)

    def write(self, vals):
        self._authorize()
        if not self.env.su and set(vals) & {'initialized_at', 'discovery_at', 'discovery_id', 'recovery_id', 'recovery_journey_id', 'aging_id', 'cost_id', 'reminder_id', 'last_success_at', 'company_id'}:
            raise AccessError('Automation checkpoints and company identity are protected.')
        return super().write(vals)

    def unlink(self):
        raise AccessError('Disable automation instead of deleting its recovery checkpoints.')

    def action_discover(self):
        for cfg in self.sorted(lambda r: (r.company_id.id, r.id)):
            cfg._authorize()
            self.env['gt.transit.automation']._discover(cfg)
        return True

    def action_process(self):
        for cfg in self.sorted(lambda r: (r.company_id.id, r.id)):
            cfg._authorize()
            self.env['gt.transit.automation']._process(cfg, manual=True)
        return True


class Job(models.Model):
    _name = 'gt.transit.sync.job'
    _description = 'Durable transit synchronization work'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    _order = 'priority desc, id'
    company_id = fields.Many2one('res.company', required=True, index=True)
    move_id = fields.Many2one('stock.move', check_company=True, ondelete='set null', index=True)
    source_id = fields.Integer(required=True, index=True)
    picking_id = fields.Many2one(related='move_id.picking_id')
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', check_company=True, index=True)
    trigger = fields.Selection([('discovery', 'Incremental discovery'), ('recovery', 'Recovery sweep'),
        ('historical', 'Historical scan'), ('manual', 'Manager request')], required=True)
    requested_by = fields.Many2one('res.users', required=True)
    generation = fields.Integer(default=1)
    completed_generation = fields.Integer(default=0)
    priority = fields.Integer(default=0)
    requested_at = fields.Datetime(required=True)
    processing_at = fields.Datetime()
    completed_at = fields.Datetime()
    next_at = fields.Datetime(required=True, index=True)
    attempts = fields.Integer(default=0)
    max_attempts = fields.Integer(required=True)
    state = fields.Selection([(k, k.replace('_', ' ').title()) for k in
        ['pending', 'processing', 'completed', 'retry_scheduled', 'failed', 'cancelled']], default='pending', required=True, index=True)
    error_summary = fields.Char()
    outcome = fields.Selection([('success', 'Success'), ('warning', 'Business warning'), ('unmatched', 'Unmatched or ambiguous'),
        ('recoverable', 'Recoverable technical failure'), ('permanent', 'Permanent or configuration failure')])
    _source_unique = models.Constraint('UNIQUE(company_id, source_id)', 'One durable synchronization identity per source move.')

    def _request(self, moves, trigger='manual', requester=None):
        jobs = self.browse()
        for company in moves.company_id.sorted('id'):
            engine = self.env['gt.transit.engine']
            engine._authorize(company, moves.filtered(lambda m: m.company_id == company))
            engine._lock(company)
            cfg = self.env['gt.transit.automation.config'].search([('company_id', '=', company.id)], limit=1)
            for move in moves.filtered(lambda m: m.company_id == company).sorted('id'):
                if not engine._boundary(move) and not self.env['gt.transit.reconciliation'].search_count([
                        ('company_id', '=', company.id), '|', ('anchor_move_id', '=', move.id),
                        ('source_move_ids', 'in', move.ids)], limit=1):
                    continue
                job = self.search([('company_id', '=', company.id), ('source_id', '=', move.id)], limit=1)
                now = fields.Datetime.now()
                if job:
                    vals = {'generation': job.generation + 1, 'requested_at': now}
                    if job.state in ('completed', 'cancelled') or trigger in ('manual', 'historical'):
                        vals.update(trigger=trigger, requested_by=(requester or self.env.user).id)
                    if job.state in ('completed', 'cancelled'):
                        vals.update(state='pending', attempts=0, next_at=now, error_summary=False,
                            max_attempts=cfg.max_attempts if cfg else 3)
                    # A failed work item requires explicit recovery; repeated polling cannot reset retries.
                    job.sudo().write(vals)
                else:
                    job = self.sudo().with_context({}).create({'company_id': company.id, 'move_id': move.id,
                        'source_id': move.id, 'trigger': trigger, 'requested_by': (requester or self.env.user).id,
                        'requested_at': now, 'next_at': now, 'max_attempts': cfg.max_attempts if cfg else 3}).with_env(self.env)
                jobs |= job
        return jobs

    def action_retry(self):
        for job in self.sorted(lambda r: (r.company_id.id, r.id)):
            engine = self.env['gt.transit.engine']
            engine._authorize(job.company_id, job)
            engine._lock(job.company_id)
            job.invalidate_recordset()
            if job.state != 'failed' or not job.move_id:
                raise UserError('Only failed work with an available source can be retried.')
            cfg = self.env['gt.transit.automation.config'].search([('company_id', '=', job.company_id.id)], limit=1)
            job.sudo().write({'state': 'pending', 'attempts': 0, 'next_at': fields.Datetime.now(), 'error_summary': False,
                'requested_by': self.env.uid, 'trigger': 'manual', 'max_attempts': cfg.max_attempts if cfg else 3})
        return True

    def action_cancel(self):
        for job in self.sorted(lambda r: (r.company_id.id, r.id)):
            engine = self.env['gt.transit.engine']
            engine._authorize(job.company_id, job)
            engine._lock(job.company_id)
            job.invalidate_recordset()
            if job.state not in ('pending', 'retry_scheduled', 'failed'):
                raise UserError('Only waiting or failed work may be cancelled.')
            job.sudo().write({'state': 'cancelled'})
            cfg = self.env['gt.transit.automation.config'].search([('company_id', '=', job.company_id.id)], limit=1)
            if cfg:
                self.env['gt.transit.notice']._close(cfg, 'synchronization_failure', work=job)
        return True


class Execution(models.Model):
    _name = 'gt.transit.sync.execution'
    _description = 'Protected technical synchronization execution history'
    _inherit = 'gt.transit.protected'
    _order = 'started_at desc, id desc'
    company_id = fields.Many2one('res.company', required=True, index=True)
    job_id = fields.Many2one('gt.transit.sync.job', ondelete='restrict', index=True)
    actor_id = fields.Many2one('res.users', required=True)
    requested_by = fields.Many2one('res.users')
    trigger = fields.Char(required=True)
    started_at = fields.Datetime(required=True, index=True)
    completed_at = fields.Datetime(required=True)
    outcome = fields.Char(required=True)
    error_summary = fields.Char()

    def _cleanup(self, cfg):
        cfg._authorize()
        records = self.search([('company_id', '=', cfg.company_id.id),
            ('completed_at', '<', fields.Datetime.now() - timedelta(days=cfg.retention_days)),
            ('outcome', 'in', ['success', 'warning', 'unmatched']),
            ('job_id.state', 'in', ['completed', 'cancelled'])], limit=cfg.batch_size)
        # Only disposable execution rows. Business records and failed work are never deleted.
        models.Model.unlink(records.sudo())


class Automation(models.AbstractModel):
    _name = 'gt.transit.automation'
    _description = 'Bounded scheduled transit processing'

    def _source_domain(self, company):
        return [('company_id', '=', company.id), ('state', 'in', ['done', 'cancel']),
            '|', ('location_id.usage', '=', 'transit'), ('location_dest_id.usage', '=', 'transit')]

    def _discover(self, cfg):
        cfg._authorize()
        engine = self.env['gt.transit.engine']
        engine._lock(cfg.company_id)
        cfg.invalidate_recordset()
        # Fixed delay makes ordinary committed writes stable. Durable registration and checkpoint are atomic.
        cutoff = fields.Datetime.now() - timedelta(minutes=2)
        domain = self._source_domain(cfg.company_id) + [('write_date', '<=', cutoff),
            '|', ('write_date', '>', cfg.discovery_at), '&', ('write_date', '=', cfg.discovery_at), ('id', '>', cfg.discovery_id)]
        moves = self.env['stock.move'].search(domain, order='write_date,id', limit=cfg.batch_size)
        self.env['gt.transit.sync.job']._request(moves, 'discovery')
        if moves:
            cfg.sudo().write({'discovery_at': moves[-1].write_date, 'discovery_id': moves[-1].id})
        # Bounded rolling recovery includes older edits to move lines, locations and relationships
        # that need not change stock.move.write_date. Historical initial dispatches are opt-in.
        domain = self._source_domain(cfg.company_id) + [('date', '>=', cfg.initialized_at), ('id', '>', cfg.recovery_id)]
        recovery = self.env['stock.move'].search(domain, order='id', limit=cfg.batch_size)
        self.env['gt.transit.sync.job']._request(recovery, 'recovery')
        cfg.sudo().write({'recovery_id': recovery[-1].id if recovery else 0})
        known = self.env['gt.transit.reconciliation'].search([('company_id', '=', cfg.company_id.id),
            ('id', '>', cfg.recovery_journey_id)], order='id', limit=cfg.batch_size)
        self.env['gt.transit.sync.job']._request(known.anchor_move_id, 'recovery')
        cfg.sudo().write({'recovery_journey_id': known[-1].id if known else 0})
        return moves

    def _process(self, cfg, manual=False):
        cfg._authorize()
        if not cfg.enabled and not manual:
            return 0
        engine = self.env['gt.transit.engine']
        # Same lock order as the single authoritative engine; no queue-before-company deadlock.
        engine._lock(cfg.company_id)
        self.env['gt.transit.sync.job'].flush_model(['company_id', 'state', 'next_at', 'priority'])
        self.env.cr.execute('''SELECT id FROM gt_transit_sync_job WHERE company_id=%s
            AND state IN ('pending','retry_scheduled') AND next_at<=%s
            ORDER BY priority DESC,id FOR UPDATE SKIP LOCKED LIMIT %s''',
            [cfg.company_id.id, fields.Datetime.now(), cfg.batch_size])
        jobs = self.env['gt.transit.sync.job'].browse([row[0] for row in self.env.cr.fetchall()])
        for job in jobs:
            job.invalidate_recordset()
            started, generation = fields.Datetime.now(), job.generation
            job.sudo().write({'state': 'processing', 'processing_at': started, 'attempts': job.attempts + 1})
            try:
                with self.env.cr.savepoint():
                    if not job.move_id.exists():
                        raise ValidationError('Source no longer available.')
                    known = self.env['gt.transit.reconciliation'].search([
                        ('company_id', '=', cfg.company_id.id), '|', ('anchor_move_id', '=', job.move_id.id),
                        ('source_move_ids', 'in', job.move_id.ids)], limit=101)
                    if len(known) > 100:
                        raise ValidationError('Source is associated with too many journeys; request a bounded manager review.')
                    # Cancellation and authorized source corrections may remove live edges.
                    # Retain previously reviewed source membership, exactly as manual refresh does.
                    seeds = job.move_id | known.anchor_move_id | known.source_move_ids | known.move_link_ids.move_id
                    graph = engine._graph(seeds, cfg.company_id)
                    previous = self.env['gt.transit.reconciliation'].search([('company_id', '=', cfg.company_id.id),
                        ('anchor_move_id', 'in', graph.ids)])
                    before = {j.id: j.source_revision for j in previous}
                    journeys = engine._sync_moves(seeds, known if len(known) == 1 else None)
                    for journey in journeys.filtered(lambda j: j.deadline_status == 'no_policy' and any(l.outstanding > 0 for l in j.line_ids)):
                        if cfg.alert_enabled:
                            period = (fields.Date.today() - fields.Date.to_date(journey.create_date)).days // cfg.reminder_days
                            if not self.env['gt.transit.notice']._notify(journey, 'missing_route_configuration', cfg.reviewer_id, 'missing_policy', period) and not cfg.reviewer_id:
                                cfg.sudo().write({'operational_warning': 'Missing route policy; configure an authorized review recipient.'})
                    outcome = 'unmatched' if any(j.physical_status == 'unmatched' for j in journeys) else 'warning' if any(j.sync_warning or j.aging_warning for j in journeys) else 'success'
                    if outcome == 'success' and any(e.current and e.cost_status not in ('known', 'zero_verified', 'not_applicable') for j in journeys for e in j.exposure_ids):
                        outcome = 'warning'
                    job.sudo().write({'state': 'completed' if job.generation == generation else 'pending',
                        'completed_generation': generation, 'completed_at': fields.Datetime.now(),
                        'reconciliation_id': journeys[:1].id, 'outcome': outcome, 'error_summary': False})
                    self.env['gt.transit.notice']._close(cfg, 'synchronization_failure', work=job)
                    cfg.sudo().write({'last_success_at': fields.Datetime.now()})
                    result = 'unmatched' if outcome == 'unmatched' else 'created' if any(j.id not in before for j in journeys) else 'updated' if any(before[j.id] != j.source_revision for j in journeys) else 'unchanged'
                    items = self.env['gt.transit.sync.run.item'].search([('job_id', '=', job.id), ('result', '=', False), ('generation', '<=', generation)])
                    for run in items.run_id:
                        run._record_results(journeys, before, job)
                    items.sudo().write({'result': result})
            except (OperationalError, IntegrityError):
                # Odoo retries database conflicts at transaction boundaries. Never consume a stale RR snapshot.
                raise
            except Exception as exc:
                # Savepoint has rolled back incomplete facts before durable failure metadata is written.
                permanent = isinstance(exc, (AccessError, ValidationError, UserError))
                retry = not permanent and job.attempts < job.max_attempts
                outcome = 'permanent' if permanent else 'recoverable'
                summary = type(exc).__name__ + ': reconciliation failed; inspect source and server diagnostics.'
                job.sudo().write({'state': 'retry_scheduled' if retry else 'failed', 'outcome': outcome,
                    'next_at': started + timedelta(minutes=cfg.retry_minutes), 'error_summary': summary})
                _logger.warning('Transit work %s failed (%s); source company %s', job.id, type(exc).__name__, cfg.company_id.id)
            self.env['gt.transit.sync.execution'].sudo().with_context({}).create({
                'company_id': cfg.company_id.id, 'job_id': job.id, 'actor_id': self.env.uid,
                'requested_by': job.requested_by.id, 'trigger': job.trigger, 'started_at': started,
                'completed_at': fields.Datetime.now(), 'outcome': outcome, 'error_summary': job.error_summary})
            if job.state == 'failed' and cfg.alert_enabled:
                try:
                    with self.env.cr.savepoint():
                        delivered = self.env['gt.transit.notice']._notify(cfg, 'synchronization_failure', cfg.reviewer_id, [job.id, job.attempts], work=job)
                        if not delivered and not cfg.reviewer_id:
                            cfg.sudo().write({'operational_warning': 'Synchronization failed; configure an authorized review recipient.'})
                except (OperationalError, IntegrityError):
                    raise
                except Exception as exc:
                    cfg.sudo().write({'operational_warning': 'Manager failure activity could not be created; review failed synchronization work.'})
                    _logger.warning('Transit failure activity unavailable for company %s (%s)', cfg.company_id.id, type(exc).__name__)
        return len(jobs)

    def _monitor(self, cfg):
        cfg._authorize()
        engine = self.env['gt.transit.engine']
        engine._lock(cfg.company_id)
        journeys = self.env['gt.transit.reconciliation'].search([('company_id', '=', cfg.company_id.id),
            ('id', '>', cfg.aging_id), ('physical_status', 'not in', ['matched', 'cancelled_before_dispatch'])], order='id', limit=cfg.batch_size)
        for journey in journeys:
            self.env['gt.transit.sync.job']._request(journey.anchor_move_id, 'recovery')
        cfg.sudo().write({'aging_id': journeys[-1].id if journeys else 0})
        # Cost refresh also covers completed journeys when quantity/cost availability changed.
        due = self.env['gt.transit.exposure'].search([('company_id', '=', cfg.company_id.id), ('current', '=', True),
            ('checked_at', '<=', fields.Datetime.now() - timedelta(hours=cfg.cost_refresh_hours))], order='checked_at,id', limit=cfg.batch_size)
        for journey in due.reconciliation_id.sorted('id'):
            self.env['gt.transit.exposure']._refresh(journey)

    @api.model
    def _cron_sync(self):
        return self._cron('sync')

    @api.model
    def _cron_aging(self):
        return self._cron('aging')

    @api.model
    def _cron_reminders(self):
        return self._cron('reminders')

    def _cron(self, mode):
        if (self.env.uid != self.env.ref('gt_stock_transit_reconciliation.user_transit_automation').id or
                not self.env.user.active or not self.env.user.has_group(GROUP + 'manager')):
            raise AccessError('Authorized automation user required.')
        configurations = self.env['gt.transit.automation.config'].with_context(allowed_company_ids=self.env.user.company_ids.ids).search([
            ('company_id', 'in', self.env.user.company_ids.ids), ('enabled', '=', True)], order='company_id')
        for original in configurations:
            company_id, config_id = original.company_id.id, original.id
            for attempt in range(3):
                service = self.with_context(allowed_company_ids=[company_id]).with_company(self.env['res.company'].browse(company_id))
                cfg = service.env['gt.transit.automation.config'].browse(config_id)
                try:
                    if mode == 'sync':
                        service._discover(cfg)
                        service._process(cfg)
                        service.env['gt.transit.sync.run']._advance_company(cfg)
                        service.env['gt.transit.sync.execution']._cleanup(cfg)
                    elif mode == 'aging' and cfg.aging_enabled:
                        service._monitor(cfg)
                        service._process(cfg)
                    elif mode == 'reminders' and cfg.reminders_enabled:
                        service.env['gt.transit.notice']._remind(cfg)
                    break
                except OperationalError:
                    # Cron does not use HTTP's retry wrapper. Restart this entire company
                    # transaction, keeping already committed company batches intact.
                    self.env['ir.cron']._rollback_progress()
                    if attempt == 2:
                        raise
            # Supported cron batch boundary; private helpers never commit manual transactions.
            if not self.env['ir.cron']._commit_progress(1, remaining=0):
                return
        return True


class Journey(models.Model):
    _inherit = 'gt.transit.reconciliation'
    last_successful_refresh = fields.Datetime(readonly=True)
    last_sync_attempt = fields.Datetime(compute='_compute_work_state')
    synchronization_status = fields.Char(compute='_compute_work_state')
    sync_pending = fields.Boolean(compute='_compute_work_state')

    def _compute_work_state(self):
        for journey in self:
            # Non-financial operational metadata only, accessible under existing company rules.
            jobs = self.env['gt.transit.sync.job'].sudo().search([('company_id', '=', journey.company_id.id),
                ('source_id', 'in', journey.source_move_ids.ids + journey.anchor_move_id.ids)])
            journey.last_sync_attempt = max((t for t in jobs.mapped('processing_at') if t), default=False)
            journey.sync_pending = any(j.state in ('pending', 'processing', 'retry_scheduled') for j in jobs)
            journey.synchronization_status = 'Pending' if journey.sync_pending else 'Failed' if any(j.state == 'failed' for j in jobs) else 'Current snapshot' if journey.last_successful_refresh else 'Not refreshed'

    def action_request_sync(self):
        for journey in self.sorted(lambda r: (r.company_id.id, r.id)):
            self.env['gt.transit.engine']._authorize(journey.company_id, journey)
            self.env['gt.transit.sync.job']._request(journey.anchor_move_id, 'manual')
        return True

    def action_sync_history(self):
        self.ensure_one()
        self.env['gt.transit.engine']._authorize(self.company_id, self)
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.sync.job', 'view_mode': 'list,form',
                'domain': [('company_id', '=', self.company_id.id), ('source_id', 'in', self.source_move_ids.ids + self.anchor_move_id.ids)]}
