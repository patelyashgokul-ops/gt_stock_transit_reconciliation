from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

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
    _duration_valid = models.Constraint('CHECK(duration_hours > 0 AND warning_hours >= 0 AND warning_hours <= duration_hours)', 'Invalid elapsed duration or warning threshold.')
    _active_route_unique = models.UniqueIndex('(company_id, source_warehouse_id, destination_warehouse_id, transit_location_id) WHERE active')
