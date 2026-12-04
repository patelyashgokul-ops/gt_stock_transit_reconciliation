from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

class Reconciliation(models.Model):
    _name = 'gt.transit.reconciliation'
    _description = 'Stock transit journey'
    _inherit = ['gt.transit.protected', 'gt.transit.route.validation', 'mail.thread', 'mail.activity.mixin']
    name = fields.Char(required=True, copy=False, index=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    source_warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, index=True)
    destination_warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, index=True)
    transit_location_id = fields.Many2one('stock.location', required=True, check_company=True)
    identity_key = fields.Char(required=True, copy=False, index=True)
    _identity_unique = models.Constraint('UNIQUE(company_id, identity_key)', 'Journey identity must be unique per company.')
    _reference_unique = models.Constraint('UNIQUE(company_id, name)', 'Reference must be unique per company.')
    physical_status = fields.Selection([(x, x.replace('_', ' ').title()) for x in ['pending_dispatch', 'in_transit', 'partially_received', 'matched', 'difference_detected', 'unmatched', 'cancelled_before_dispatch']], default='pending_dispatch', required=True, index=True)
    investigation_status = fields.Selection([('none','None'),('open','Open'),('closed','Closed')], default='none', index=True)
    responsible_id = fields.Many2one('res.users', check_company=True)
    first_dispatch_at = fields.Datetime(index=True)
    last_receipt_at = fields.Datetime()
    expected_arrival_at = fields.Datetime(index=True)
    last_sync_at = fields.Datetime()
    sync_warning = fields.Text()
    source_revision = fields.Char()
    route_policy_id = fields.Many2one('gt.transit.route.policy', check_company=True)
    dispatch_picking_ids = fields.Many2many('stock.picking', 'gt_transit_dispatch_rel', check_company=True)
    receipt_picking_ids = fields.Many2many('stock.picking', 'gt_transit_receipt_rel', check_company=True)
    line_ids = fields.One2many('gt.transit.reconciliation.line', 'reconciliation_id')
    move_link_ids = fields.One2many('gt.transit.move.link', 'reconciliation_id')
    discrepancy_ids = fields.One2many('gt.transit.discrepancy', 'reconciliation_id')

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            raise AccessError('Journey creation is reserved for trusted synchronization.')
        for vals in vals_list:
            company = vals.get('company_id', self.env.company.id)
            if not vals.get('name'):
                vals['name'] = str(company) + '/' + self.env['ir.sequence'].next_by_code('gt.transit.reconciliation')
        return super().create(vals_list)
