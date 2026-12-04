from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

class Audit(models.Model):
    _name = 'gt.transit.audit'
    _description = 'Append only transit business event'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', required=True, ondelete='restrict', check_company=True, index=True)
    company_id = fields.Many2one(related='reconciliation_id.company_id', store=True, index=True)
    discrepancy_id = fields.Many2one('gt.transit.discrepancy', check_company=True, ondelete='restrict')
    event_type = fields.Char(required=True)
    actor_id = fields.Many2one('res.users', required=True)
    occurred_at = fields.Datetime(required=True, default=fields.Datetime.now, index=True)
    previous_value = fields.Text()
    new_value = fields.Text()
    description = fields.Text()
    source_revision = fields.Char()

    def write(self, vals):
        raise AccessError('Audit events are append only.')

    @api.model
    def _record_event(self, journey, event_type, description, previous_value=None, new_value=None):
        journey.check_access('read')
        if not self.env.user.has_group('gt_stock_transit_reconciliation.group_manager') or journey.company_id not in self.env.companies:
            raise AccessError('Authorized manager and company scope required.')
        return self.sudo().with_context({}).create({'reconciliation_id': journey.id, 'actor_id': self.env.uid, 'event_type': event_type, 'description': description,
            'occurred_at': fields.Datetime.now(),
            'source_revision': journey.source_revision, 'previous_value': previous_value, 'new_value': new_value})

    @api.constrains('discrepancy_id','reconciliation_id')
    def _validate_parent(self):
        for r in self:
            if r.discrepancy_id and r.discrepancy_id.reconciliation_id != r.reconciliation_id:
                raise ValidationError('Audit case must belong to the event journey.')
