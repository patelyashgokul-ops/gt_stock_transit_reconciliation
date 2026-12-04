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
    discrepancy_type = fields.Selection([('shortage', 'Shortage'), ('excess_receipt', 'Excess Receipt'), ('damage', 'Damage'), ('missing_lot', 'Missing Lot'), ('unexpected_lot', 'Unexpected Lot'), ('missing_serial', 'Missing Serial'), ('unexpected_serial', 'Unexpected Serial'), ('overdue_transit', 'Overdue Transit'), ('missing_movement_linkage', 'Missing Movement Linkage'), ('ambiguous_movement_attribution', 'Ambiguous Movement Attribution'), ('other', 'Other')], required=True)
    reason_id = fields.Many2one('gt.transit.reason', check_company=True)
    responsible_id = fields.Many2one('res.users', check_company=True)
    reported_at = fields.Datetime(default=fields.Datetime.now, readonly=True)
    quantity = fields.Float()
    uom_id = fields.Many2one('uom.uom')
    description = fields.Text()
    proposed_resolution = fields.Text()
    resolution_evidence = fields.Text()
    reviewer_id = fields.Many2one('res.users', readonly=True)
    reviewed_at = fields.Datetime(readonly=True)
    review_notes = fields.Text(readonly=True)
    submitted_revision = fields.Char(readonly=True)
    status = fields.Selection([(x,x.title()) for x in ['open','investigating','pending_approval','resolved','rejected','reopened']], default='open', readonly=True, tracking=True)
    _reference_unique = models.Constraint('UNIQUE(company_id,name)', 'Case reference must be unique per company.')

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if set(vals) & {'status','reviewer_id','reviewed_at','review_notes','submitted_revision','name','reported_at'}:
                raise AccessError('Case review metadata is system managed.')
            journey = self.env['gt.transit.reconciliation'].browse(vals.get('reconciliation_id'))
            journey.check_access('read')
            # Context defaults are caller-controlled too; force initial review metadata.
            vals.update(status='open', reviewer_id=False, reviewed_at=False,
                        review_notes=False, submitted_revision=False, reported_at=fields.Datetime.now())
            vals['name'] = str(journey.company_id.id) + '/' + self.env['ir.sequence'].with_company(journey.company_id).next_by_code('gt.transit.discrepancy')
        return super().create(vals_list)

    def write(self, vals):
        if set(vals) - {'description','proposed_resolution','resolution_evidence','reason_id','responsible_id'}:
            raise AccessError('Only investigation descriptions and evidence may be edited in Phase 1.')
        return super().write(vals)

    @api.constrains('line_id','reconciliation_id')
    def _validate_line(self):
        for r in self:
            if r.line_id and r.line_id.reconciliation_id != r.reconciliation_id:
                raise ValidationError('Affected line must belong to the journey.')

    def unlink(self):
        raise AccessError('Investigation history cannot be deleted.')

    @api.constrains('quantity','uom_id','line_id','reason_id','discrepancy_type')
    def _validate_case_identity(self):
        for r in self:
            if r.quantity < 0 or (r.quantity and not r.uom_id):
                raise ValidationError('Reported quantity requires a UoM and cannot be negative.')
            if r.line_id and r.uom_id and r.uom_id != r.line_id.uom_id:
                raise ValidationError('Case quantity must use the affected line reference UoM.')
            if r.reason_id.discrepancy_type and r.reason_id.discrepancy_type != r.discrepancy_type:
                raise ValidationError('Reason does not apply to this discrepancy type.')
