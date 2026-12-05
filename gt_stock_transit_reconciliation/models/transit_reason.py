from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError


class DiscrepancyKind(models.Model):
    _name = 'gt.transit.discrepancy.kind'
    _description = 'Discrepancy reason applicability'
    _inherit = 'gt.transit.protected'
    name = fields.Char(required=True)
    code = fields.Char(required=True, index=True)
    _code_unique = models.Constraint('UNIQUE(code)', 'Discrepancy type code must be unique.')

class Reason(models.Model):
    _name = 'gt.transit.reason'
    _description = 'Transit discrepancy reason'
    name = fields.Char(required=True)
    code = fields.Char(required=True)
    company_id = fields.Many2one('res.company', index=True, default=lambda self: self.env.company)
    active = fields.Boolean(default=True)
    description = fields.Text()
    evidence_required = fields.Boolean()
    explanation_required = fields.Boolean(default=True)
    stock_reference_required = fields.Boolean()
    applicable_type_ids = fields.Many2many('gt.transit.discrepancy.kind', string='Applicable discrepancy types',
        help='Empty means all types, subject to the legacy single-type restriction if configured.')
    discrepancy_type = fields.Selection([('shortage', 'Shortage'), ('excess_receipt', 'Excess Receipt'), ('damage', 'Damage'), ('missing_lot', 'Missing Lot'), ('unexpected_lot', 'Unexpected Lot'), ('missing_serial', 'Missing Serial'), ('unexpected_serial', 'Unexpected Serial'), ('overdue_transit', 'Overdue Transit'), ('missing_movement_linkage', 'Missing Movement Linkage'), ('ambiguous_movement_attribution', 'Ambiguous Movement Attribution'), ('other', 'Other')])
    _code_unique = models.UniqueIndex('(COALESCE(company_id, 0), code)')

    @api.model_create_multi
    def create(self, vals_list):
        vals_list = [dict(vals) for vals in vals_list]
        if not self.env.su:
            for vals in vals_list:
                company_id = vals.get('company_id', self.env.context.get('default_company_id', self.env.company.id))
                if type(company_id) is not int or company_id not in self.env.companies.ids:
                    raise AccessError('Create a reason in an active authorized company. Shared reference reasons are system managed.')
                vals['company_id'] = company_id
        return super().create(vals_list)

    def write(self, vals):
        self.check_access('write')
        if not self.env.su and any(not reason.company_id or reason.company_id not in self.env.companies for reason in self):
            raise AccessError('Shared reference reasons are system managed. Configure a company-specific reason instead.')
        for reason in self:
            if ('company_id' in vals and (vals['company_id'] or False) != (reason.company_id.id or False)) or (
                    'code' in vals and vals['code'] != reason.code):
                raise ValidationError('Reason code and company scope are stable identities. Archive this reason and create a new configuration.')
        return super().write(vals)
