from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

class Link(models.Model):
    _name = 'gt.transit.move.link'
    _description = 'Attributed stock movement allocation'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', required=True, ondelete='restrict', check_company=True, index=True)
    company_id = fields.Many2one(related='reconciliation_id.company_id', store=True, index=True)
    line_id = fields.Many2one('gt.transit.reconciliation.line', required=True, check_company=True, ondelete='restrict')
    move_id = fields.Many2one('stock.move', required=True, check_company=True, ondelete='restrict', index=True)
    move_line_id = fields.Many2one('stock.move.line', required=True, check_company=True, ondelete='restrict', index=True)
    product_id = fields.Many2one(related='line_id.product_id')
    lot_id = fields.Many2one(related='line_id.lot_id')
    source_uom_id = fields.Many2one('uom.uom', required=True)
    normalized_quantity = fields.Float(required=True)
    contribution_type = fields.Selection([(x,x) for x in ['dispatch','receipt','dispatch_reversal','receipt_reversal']], required=True)
    attribution_method = fields.Selection([('chain','Verified chain'),('manual','Approved allocation')], required=True)
    movement_at = fields.Datetime(required=True, index=True)
    source_revision = fields.Char(required=True)
    allocation_key = fields.Char(required=True)
    review_reference = fields.Char()
    current = fields.Boolean(default=True, index=True)
    original_quantity = fields.Float()
    source_location_id = fields.Many2one('stock.location', check_company=True)
    destination_location_id = fields.Many2one('stock.location', check_company=True)
    owner_id = fields.Many2one(related='line_id.owner_id')
    picking_id = fields.Many2one(related='move_id.picking_id')
    manual_allocation_id = fields.Many2one('gt.transit.manual.allocation', check_company=True)
    active = fields.Boolean(default=True, index=True)
    original_quantity = fields.Float()
    source_location_id = fields.Many2one('stock.location', check_company=True)
    destination_location_id = fields.Many2one('stock.location', check_company=True)
    acting_manager_id = fields.Many2one('res.users')
    confirmed_at = fields.Datetime()
    revoked_at = fields.Datetime()
    revocation_reason = fields.Text()
    _allocation_unique = models.Constraint('UNIQUE(allocation_key, company_id)', 'Duplicate allocation identity.')

    @api.constrains('move_id','move_line_id','line_id','normalized_quantity','source_uom_id')
    def _validate_source(self):
        for r in self:
            if not r.current:
                continue
            if not r.active:
                continue
            ml = r.move_line_id
            if r.line_id.reconciliation_id != r.reconciliation_id or ml.move_id != r.move_id or r.move_id.state != 'done' or ml.company_id != r.company_id or ml.product_id != r.product_id or ml.lot_id != r.lot_id or ml.owner_id != r.line_id.owner_id or ml.uom_id != r.source_uom_id:
                raise ValidationError('Completed source movement identity is inconsistent.')
            self.env.cr.execute('SELECT id FROM stock_move_line WHERE id = %s FOR UPDATE', [ml.id])
            others = self.search([('move_line_id','=',ml.id),('id','!=',r.id),('current','=',True)])
            capacity = ml.uom_id._compute_quantity(ml.quantity, r.product_id.uom_id, round=False)
            if r.normalized_quantity <= 0 or r.product_id.uom_id.compare(sum(others.mapped('normalized_quantity')) + r.normalized_quantity, capacity) > 0:
                raise ValidationError('Source quantity cannot be allocated more than once.')
