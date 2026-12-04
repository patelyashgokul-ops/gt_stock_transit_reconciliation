"""Persistent identities survive completion of native activities."""
from odoo import fields, models
from odoo.exceptions import AccessError, ValidationError
from .reconciliation_engine import digest


class Notice(models.Model):
    _name = 'gt.transit.notice'
    _description = 'Protected transit notification delivery identity'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    company_id = fields.Many2one('res.company', required=True, index=True)
    identity = fields.Char(required=True, index=True)
    model_name = fields.Char(required=True)
    record_id = fields.Integer(required=True)
    event = fields.Char(required=True)
    recipient_id = fields.Many2one('res.users', required=True)
    activity_id = fields.Many2one('mail.activity', ondelete='set null')
    delivered_at = fields.Datetime(required=True)
    work_id = fields.Many2one('gt.transit.sync.job', check_company=True, ondelete='restrict', index=True)
    _identity_unique = models.Constraint('UNIQUE(company_id, identity)', 'Notification episode already delivered.')

    def _notify(self, record, event, recipient, episode, period=0, work=None):
        company = record.company_id
        if record._name == 'gt.transit.discrepancy':
            record._authorize()
            self.env['gt.transit.engine']._serialize_company(company)
        else:
            self.env['gt.transit.engine']._authorize(company, record)
            self.env['gt.transit.engine']._lock(company)
        if work:
            self.env['gt.transit.engine']._authorize(company, work)
        if not recipient or not recipient.active or company not in recipient.company_ids or not recipient.has_group('gt_stock_transit_reconciliation.group_user'):
            self._recipient_warning(company)
            return False
        try:
            record.with_user(recipient).with_context(allowed_company_ids=[company.id]).check_access('read')
        except AccessError:
            self._recipient_warning(company)
            return False
        identity = digest([company.id, record._name, record.id, event, episode, recipient.id, period])
        if self.sudo().search_count([('company_id', '=', company.id), ('identity', '=', identity)], limit=1):
            return False
        # Journey facts intentionally grant managers read-only CRUD. Elevate only the
        # exact validated parent's native activity creation after recipient/access checks.
        activity = record.sudo().with_context(mail_activity_quick_update=True, mail_create_nosubscribe=True,
            mail_notify_force_send=False, mail_activity_automation_skip=False).activity_schedule('mail.mail_activity_data_todo',
                user_id=recipient.id, summary='Transit: ' + event.replace('_', ' ').title(),
                note='Review current operational source facts and the recorded transit workflow.',
                date_deadline=(record.investigation_due or fields.Date.today()) if record._name == 'gt.transit.discrepancy' else fields.Date.today())
        self.sudo().with_context({}).create({'company_id': company.id, 'identity': identity,
            'model_name': record._name, 'record_id': record.id, 'event': event,
            'recipient_id': recipient.id, 'activity_id': activity.id, 'delivered_at': fields.Datetime.now(),
            'work_id': work.id if work else False})
        return True

    def _close(self, record, event, work=None):
        """Complete exact owned native alerts, preserving the delivery ledger."""
        record.ensure_one()
        company = record.company_id
        self.env['gt.transit.engine']._authorize(company, record)
        self.env['gt.transit.engine']._lock(company)
        domain = [('company_id', '=', company.id), ('model_name', '=', record._name),
            ('record_id', '=', record.id), ('event', '=', event), ('activity_id.active', '=', True),
            ('activity_id.res_model', '=', record._name), ('activity_id.res_id', '=', record.id),
            ('activity_id.transit_company_id', '=', company.id)]
        if work:
            self.env['gt.transit.engine']._authorize(company, work)
            domain.append(('work_id', '=', work.id))
        notices = self.sudo().search(domain, order='id', limit=100)
        notices.activity_id.with_context(mail_activity_quick_update=True,
            mail_notify_force_send=False).action_feedback(
                feedback='Transit alert resolved or superseded by a recorded synchronization result.')

    def _recipient_warning(self, company):
        # Called only after the precise parent/company authorization in _notify.
        cfg = self.env['gt.transit.automation.config'].sudo().search([('company_id', '=', company.id)], limit=1)
        cfg.write({'operational_warning': 'Activity recipient unavailable; configure a currently authorized responsible user.'})

    def _remind(self, cfg):
        cfg._authorize()
        self.env['gt.transit.engine']._lock(cfg.company_id)
        cases = self.env['gt.transit.discrepancy'].search([('company_id', '=', cfg.company_id.id),
            ('id', '>', cfg.reminder_id), ('status', '!=', 'resolved')], order='id', limit=cfg.batch_size)
        today = fields.Date.today()
        for case in cases:
            event = 'review_reminder' if case.status == 'pending_approval' else 'unassigned_investigation' if not case.responsible_id else 'investigation_reminder'
            owner = cfg.reviewer_id if case.status == 'pending_approval' or not case.responsible_id else case.responsible_id
            age = (today - fields.Date.to_date(case.reminder_anchor_at or case.create_date)).days
            if age < cfg.reminder_days and case.responsible_id:
                continue
            period = age // cfg.reminder_days
            # Existing event activity is sufficient until a configured reminder period.
            self._notify(case, event, owner, case.case_revision, period)
        cfg.sudo().write({'reminder_id': cases[-1].id if cases else 0})


class Case(models.Model):
    _inherit = 'gt.transit.discrepancy'
    reminder_anchor_at = fields.Datetime(readonly=True)

    def _activity(self, event, recipient, replace=True):
        self._authorize()
        cfg = self.env['gt.transit.automation.config'].sudo().search([('company_id', '=', self.company_id.id)], limit=1)
        if cfg and not cfg.activities_enabled:
            return False
        try:
            self._check_owner(recipient)
        except (AccessError, ValidationError):
            self._event('activity_recipient_unavailable', 'Assign a currently authorized investigator before continuing review.')
            return False
        notice = self.env['gt.transit.notice']
        identity = digest([self.company_id.id, self._name, self.id, event, self.case_revision, recipient.id, 0])
        if notice.sudo().search_count([('company_id', '=', self.company_id.id), ('identity', '=', identity)], limit=1):
            return False
        if replace:
            self._close_activities()
        delivered = notice._notify(self, event, recipient, self.case_revision)
        if delivered:
            self._set({'reminder_anchor_at': fields.Datetime.now()})
        return delivered


class Configuration(models.Model):
    _name = 'gt.transit.automation.config'
    _inherit = ['gt.transit.automation.config', 'mail.thread', 'mail.activity.mixin']

    def _notify_get_recipients(self, message, **kwargs):
        from .transit_mail_security import current_recipients
        return current_recipients(self, super()._notify_get_recipients(message, **kwargs))
