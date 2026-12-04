from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

class Line(models.Model):
    _name = 'gt.transit.reconciliation.line'
    _description = 'Transit product tracking identity'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', required=True, ondelete='restrict', check_company=True, index=True)
    company_id = fields.Many2one(related='reconciliation_id.company_id', store=True, index=True)
    product_id = fields.Many2one('product.product', required=True, check_company=True, index=True)
    uom_id = fields.Many2one('uom.uom', required=True)
    lot_id = fields.Many2one('stock.lot', check_company=True)
    owner_id = fields.Many2one('res.partner', check_company=True)
    planned_quantity = fields.Float()
    gross_dispatched = fields.Float()
    dispatch_reversals = fields.Float()
    gross_received = fields.Float()
    receipt_reversals = fields.Float()
    net_dispatched = fields.Float(compute='_compute_quantities')
    net_received = fields.Float(compute='_compute_quantities')
    outstanding = fields.Float(compute='_compute_quantities')
    excess = fields.Float(compute='_compute_quantities')
    reported_damage = fields.Float()
    outstanding_since = fields.Datetime(index=True)
    ambiguous = fields.Boolean(default=True)
    invalid_source = fields.Boolean(default=False, help='Engine detected invalid negative physical source facts.')
    matching_status = fields.Selection([('unmatched','Unmatched'),('matched','Matched'),('difference','Difference')], default='unmatched')
    move_link_ids = fields.One2many('gt.transit.move.link', 'line_id')

    @api.depends('gross_dispatched','dispatch_reversals','gross_received','receipt_reversals')
    def _compute_quantities(self):
        for r in self:
            r.net_dispatched = r.gross_dispatched - r.dispatch_reversals
            r.net_received = r.gross_received - r.receipt_reversals
            difference = r.uom_id.round(r.net_dispatched-r.net_received) if r.uom_id else 0
            r.outstanding = max(difference, 0)
            r.excess = max(-difference, 0)

    @api.constrains('product_id','lot_id','uom_id','gross_dispatched','gross_received','dispatch_reversals','receipt_reversals','matching_status','ambiguous')
    def _validate_identity(self):
        for r in self:
            if r.uom_id != r.product_id.uom_id or (r.lot_id and r.lot_id.product_id != r.product_id):
                raise ValidationError('Use product reference UoM and matching lot identity.')
            if min(r.gross_dispatched,r.gross_received,r.dispatch_reversals,r.receipt_reversals) < 0 or (not r.invalid_source and min(r.net_dispatched,r.net_received) < 0):
                raise ValidationError('Inconsistent source quantities require review.')

            if r.matching_status == 'matched' and (r.ambiguous or (r.product_id.tracking != 'none' and not r.lot_id) or r.product_id.uom_id.compare(r.net_dispatched,r.net_received)):
                raise ValidationError('Uncertain or physically different quantities cannot be matched.')
