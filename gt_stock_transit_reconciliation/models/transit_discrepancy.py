from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

class Case(models.Model):
    _name = 'gt.transit.discrepancy'
    _description = 'Transit investigation case'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True
    name = fields.Char(required=True, default='New', readonly=True)
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', required=True, ondelete='restrict', check_company=True, index=True)
    company_id = fields.Many2one(related='reconciliation_id.company_id', store=True, index=True)
    line_id = fields.Many2one('gt.transit.reconciliation.line', check_company=True, ondelete='restrict')
    discrepancy_type = fields.Selection([('shortage', 'Shortage'), ('excess_receipt', 'Excess Receipt'), ('damage', 'Damage'), ('missing_lot', 'Missing Lot'), ('unexpected_lot', 'Unexpected Lot'), ('missing_serial', 'Missing Serial'), ('unexpected_serial', 'Unexpected Serial'), ('overdue_transit', 'Overdue Transit'), ('missing_movement_linkage', 'Missing Movement Linkage'), ('ambiguous_movement_attribution', 'Ambiguous Movement Attribution'), ('owner_mismatch', 'Owner mismatch'), ('invalid_reversal', 'Invalid reversal'), ('inconsistent_source_quantity', 'Inconsistent source quantity'), ('other', 'Other')], required=True)
    reason_id = fields.Many2one('gt.transit.reason', check_company=True)
    responsible_id = fields.Many2one('res.users', check_company=True, index=True)
    reported_at = fields.Datetime(default=fields.Datetime.now, readonly=True)
    quantity = fields.Float(aggregator=False)
    uom_id = fields.Many2one('uom.uom', string='Unit of Measure')
    description = fields.Text()
    proposed_resolution = fields.Text()
    resolution_evidence = fields.Text()
    reviewer_id = fields.Many2one('res.users', readonly=True)
    reviewed_at = fields.Datetime(readonly=True)
    review_notes = fields.Text(readonly=True)
    submitted_revision = fields.Char(readonly=True)
    status = fields.Selection([(x,x.title()) for x in ['open','investigating','pending_approval','resolved','rejected','reopened']], default='open', readonly=True, tracking=True, index=True)
    _reference_unique = models.Constraint('UNIQUE(company_id,name)', 'Case reference must be unique per company.')

