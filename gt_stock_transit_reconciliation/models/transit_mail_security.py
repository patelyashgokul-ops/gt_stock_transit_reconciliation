"""Global company boundaries supplement mail's assignee/author permissions."""
from odoo import api, fields, models
from odoo.exceptions import AccessError
from odoo.fields import Domain

TRANSIT_MODELS = ('gt.transit.discrepancy', 'gt.transit.reconciliation', 'gt.transit.automation.config')


def role_domain(records, domain, model_field):
    if not records.env.su and not records.env.user.has_group('gt_stock_transit_reconciliation.group_manager'):
        domain &= Domain(model_field, '!=', 'gt.transit.automation.config')
    if not records.env.su and not records.env.user.has_group('gt_stock_transit_reconciliation.group_user'):
        return domain & Domain(model_field, 'not in', TRANSIT_MODELS)
    return domain


def current_recipients(record, recipients):
    result = []
    for recipient in recipients:
        user = record.env['res.users'].browse(recipient.get('uid')).exists()
        if (user and user.active and record.company_id in user.company_ids and
            user.has_group('gt_stock_transit_reconciliation.group_user') and
            record.with_user(user).with_context(allowed_company_ids=[record.company_id.id]).has_access('read')):
            result.append(recipient)
    return result


def target_company(records, model_field):
    targets = {}
    for model in TRANSIT_MODELS:
        selected = records.filtered(lambda r: r[model_field] == model and r.res_id)
        # Exact referenced IDs only. No elevated discovery of business records.
        docs = records.env[model].sudo().browse(selected.mapped('res_id')).exists()
        targets[model] = {d.id: d.company_id.id for d in docs}
    for record in records:
        record.transit_company_id = targets.get(record[model_field], {}).get(record.res_id, False)


class Activity(models.Model):
    _inherit = 'mail.activity'
    transit_company_id = fields.Many2one('res.company', compute='_compute_transit_company', store=True, index=True)

    @api.depends('res_model', 'res_id')
    def _compute_transit_company(self):
        target_company(self, 'res_model')

    def _access_domain(self, operation):
        return role_domain(self, super()._access_domain(operation), 'res_model')


class Message(models.Model):
    _inherit = 'mail.message'
    transit_company_id = fields.Many2one('res.company', compute='_compute_transit_company', store=True, index=True)

    @api.depends('model', 'res_id')
    def _compute_transit_company(self):
        target_company(self, 'model')

    def _access_domain(self, operation):
        return role_domain(self, super()._access_domain(operation), 'model')


class Attachment(models.Model):
    _inherit = 'ir.attachment'
    transit_company_id = fields.Many2one('res.company', compute='_compute_transit_company', store=True, index=True)

    @api.depends('res_model', 'res_id')
    def _compute_transit_company(self):
        target_company(self, 'res_model')

    def _access_domain(self, operation):
        return role_domain(self, super()._access_domain(operation), 'res_model')


def authorized_partners(records, partner_ids):
    if records.env.su:
        # Trusted server-side administration retains Odoo's superuser semantics.
        # Neither a public RPC parameter nor a context value can enable su.
        return
    partners = records.env['res.partner'].browse(partner_ids or []).exists()
    partners.check_access('read')
    for record in records:
        record.check_access('read')
        for partner in partners:
            if not any(user.active and record.company_id in user.company_ids and
                       user.has_group('gt_stock_transit_reconciliation.group_user')
                       for user in partner.user_ids):
                raise AccessError('Transit followers and recipients require authorized company and reconciliation access.')


class CaseMail(models.Model):
    _inherit = 'gt.transit.discrepancy'

    def message_subscribe(self, partner_ids=None, subtype_ids=None):
        authorized_partners(self, partner_ids)
        return super().message_subscribe(partner_ids=partner_ids, subtype_ids=subtype_ids)

    def message_post(self, *, partner_ids=None, **kwargs):
        authorized_partners(self, partner_ids)
        return super().message_post(partner_ids=partner_ids, **kwargs)

    def _notify_get_recipients(self, message, **kwargs):
        return current_recipients(self, super()._notify_get_recipients(message, **kwargs))


class JourneyMail(models.Model):
    _inherit = 'gt.transit.reconciliation'

    def message_subscribe(self, partner_ids=None, subtype_ids=None):
        authorized_partners(self, partner_ids)
        return super().message_subscribe(partner_ids=partner_ids, subtype_ids=subtype_ids)

    def _notify_get_recipients(self, message, **kwargs):
        return current_recipients(self, super()._notify_get_recipients(message, **kwargs))
