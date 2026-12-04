from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
import math

class Policy(models.Model):
    _name = 'gt.transit.route.policy'
    _description = 'Elapsed transit route policy'
    _inherit = 'gt.transit.route.validation'
    name = fields.Char(required=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    source_warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, index=True)
    destination_warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, index=True)
    transit_location_id = fields.Many2one('stock.location', required=True, check_company=True)
    duration_hours = fields.Float(required=True, help='Elapsed hours, without a business calendar.')
    warning_hours = fields.Float()
    responsible_id = fields.Many2one('res.users', check_company=True)
    active = fields.Boolean(default=True)
    duration_unit = fields.Selection([('hours', 'Hours'), ('days', 'Days')], default='hours', required=True)
    duration_display = fields.Float(compute='_compute_duration_display', inverse='_inverse_duration_display')
    auto_create_cases = fields.Boolean(default=False)
    revision = fields.Integer(default=1, readonly=True, copy=False)
    _duration_valid = models.Constraint('CHECK(duration_hours > 0 AND warning_hours >= 0 AND warning_hours <= duration_hours)', 'Invalid elapsed duration or warning threshold.')
    _active_route_unique = models.UniqueIndex('(company_id, source_warehouse_id, destination_warehouse_id, transit_location_id) WHERE active')

    @api.model_create_multi
    def create(self, vals_list):
        prepared = []
        for incoming in vals_list:
            vals = dict(incoming)
            if 'revision' in vals:
                raise AccessError('Policy revision is system managed.')
            if 'duration_display' in vals:
                vals['duration_hours'] = vals.pop('duration_display') * (24 if vals.get('duration_unit') == 'days' else 1)
            vals['revision'] = 1
            prepared.append(vals)
        return super().create(prepared)

    @api.depends('duration_hours', 'duration_unit')
    def _compute_duration_display(self):
        for record in self:
            record.duration_display = record.duration_hours / (24 if record.duration_unit == 'days' else 1)

    def _inverse_duration_display(self):
        for record in self:
            record.duration_hours = record.duration_display * (24 if record.duration_unit == 'days' else 1)

    def write(self, vals):
        self.check_access('write')
        if 'company_id' in vals and any(record.company_id.id != vals['company_id'] for record in self):
            raise ValidationError('A route policy company is immutable. Archive it and create a new policy for another company.')
        if 'revision' in vals:
            raise AccessError('Policy revision is system managed.')
        result = super().write(vals)
        if vals:
            for record in self:
                super(Policy, record).write({'revision': record.revision + 1})
        return result

    @api.constrains('duration_hours', 'warning_hours', 'responsible_id', 'company_id')
    def _validate_operational_policy(self):
        for record in self:
            if not all(math.isfinite(v) for v in (record.duration_hours, record.warning_hours)):
                raise ValidationError('Durations must be finite elapsed hours.')
            owner = record.responsible_id
            if owner and (not owner.active or record.company_id not in owner.company_ids or
                          not owner.has_group('gt_stock_transit_reconciliation.group_user')):
                raise ValidationError('Investigation owner requires reconciliation and company access.')
