from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

class Protected(models.AbstractModel):
    _name = 'gt.transit.protected'
    _description = 'Protected transit source facts'

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            raise AccessError('Source facts can only be created by trusted internal operations.')
        return super().create(vals_list)

    def write(self, vals):
        if not self.env.su:
            raise AccessError('Source facts cannot be edited through generic CRUD.')
        return super().write(vals)

    def unlink(self):
        raise AccessError('Historical transit records cannot be deleted.')


class RouteValidation(models.AbstractModel):
    _name = 'gt.transit.route.validation'
    _description = 'Same company route invariants'
    _check_company_auto = True

    @api.constrains('company_id', 'source_warehouse_id', 'destination_warehouse_id', 'transit_location_id')
    def _validate_route(self):
        for r in self:
            if r.source_warehouse_id and r.source_warehouse_id == r.destination_warehouse_id:
                raise ValidationError('Warehouses must differ.')
            if any(w.company_id != r.company_id for w in r.source_warehouse_id | r.destination_warehouse_id):
                raise ValidationError('Warehouses must belong to the journey company.')
            if r.transit_location_id.usage != 'transit' or r.transit_location_id.company_id not in (r.company_id, self.env['res.company']):
                raise ValidationError('Use an eligible same-company or shared transit location.')
