"""Restricted operational estimates; never accounting or physical loss facts."""
import math
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from .reconciliation_engine import digest


class Exposure(models.Model):
    _name = 'gt.transit.exposure'
    _description = 'Estimated physical outstanding stock value'
    _inherit = 'gt.transit.protected'
    _check_company_auto = True
    _order = 'captured_at desc, id desc'

    company_id = fields.Many2one('res.company', required=True, index=True)
    reconciliation_id = fields.Many2one('gt.transit.reconciliation', required=True, check_company=True, index=True)
    line_id = fields.Many2one('gt.transit.reconciliation.line', required=True, check_company=True, index=True)
    product_id = fields.Many2one('product.product', required=True, check_company=True, index=True)
    category_id = fields.Many2one(related='product_id.categ_id', store=True, index=True)
    lot_id = fields.Many2one('stock.lot', check_company=True)
    uom_id = fields.Many2one('uom.uom', required=True)
    currency_id = fields.Many2one('res.currency', required=True)
    source_warehouse_id = fields.Many2one(related='reconciliation_id.source_warehouse_id', store=True, index=True)
    destination_warehouse_id = fields.Many2one(related='reconciliation_id.destination_warehouse_id', store=True, index=True)
    deadline_status = fields.Selection(related='reconciliation_id.deadline_status', store=True, index=True)
    aging_bucket = fields.Selection(related='reconciliation_id.aging_bucket', store=True, index=True)
    physical_status = fields.Selection(related='reconciliation_id.physical_status', store=True, index=True)
    quantity = fields.Float(string='Physically Outstanding Quantity', required=True, digits='Product Unit', aggregator=False)
    unit_cost = fields.Float(string='Estimated Unit Cost', min_display_digits='Product Price', aggregator=False)
    value = fields.Monetary(string='Estimated Outstanding Value', currency_field='currency_id', aggregator=False)
    raw_value = fields.Float(digits=(24, 8), aggregator=False)
    cost_basis = fields.Char(default='Current company product cost at calculation time', required=True)
    cost_status = fields.Selection([(k, v) for k, v in [
        ('known', 'Positive company cost'), ('zero_verified', 'Explicitly verified zero cost'), ('zero_unverified', 'Unverified zero cost'),
        ('invalid', 'Invalid cost'), ('unavailable', 'Unavailable cost'),
        ('third_party', 'Third-party ownership excluded'), ('uncertain', 'Uncertain physical attribution'),
        ('not_applicable', 'No outstanding quantity')]], required=True, index=True)
    warning = fields.Char()
    captured_at = fields.Datetime(required=True, index=True)
    checked_at = fields.Datetime(required=True)
    source_revision = fields.Char(required=True)
    signature = fields.Char(required=True)
    current = fields.Boolean(default=True, index=True)
    previous_id = fields.Many2one('gt.transit.exposure', ondelete='restrict')
    actor_id = fields.Many2one('res.users', required=True)
    definitely_overdue_value = fields.Float(compute='_compute_overdue_value', store=True, digits=(24, 8), aggregator=False)

    @api.depends('raw_value', 'deadline_status', 'reconciliation_id.aging_confidence')
    def _compute_overdue_value(self):
        for row in self:
            row.definitely_overdue_value = row.raw_value if row.deadline_status == 'overdue' and row.reconciliation_id.aging_confidence == 'exact' else 0

    def init(self):
        self.env.cr.execute('''CREATE UNIQUE INDEX IF NOT EXISTS gt_transit_exposure_current_unique
            ON gt_transit_exposure(line_id) WHERE current''')

    def _refresh(self, journey):
        engine = self.env['gt.transit.engine']
        engine._authorize(journey.company_id, journey)
        # The company guard serializes snapshots with source synchronization and approvals.
        engine._lock(journey.company_id)
        journey.invalidate_recordset()
        lines = journey.line_ids
        products = lines.product_id.with_company(journey.company_id)
        products.check_access('read')
        costs = {p.id: p.standard_price for p in products}
        attestations = self.env['gt.transit.cost.attestation'].search([('company_id', '=', journey.company_id.id),
            ('product_id', 'in', products.ids)], order='id desc')
        verified = {r.product_id.id for r in attestations if r.product_write_at == r.product_id.write_date}
        old = {r.line_id.id: r for r in self.search([('reconciliation_id', '=', journey.id), ('current', '=', True)])}
        now = fields.Datetime.now()
        for line in lines:
            cost = costs.get(line.product_id.id)
            qty = max(line.outstanding, 0)
            status, warning = 'known', ''
            if line.ambiguous or line.invalid_source:
                status, warning = 'uncertain', 'Physical attribution requires investigation.'
            elif not qty:
                status = 'not_applicable'
            elif line.owner_id:
                status, warning = 'third_party', 'Owner stock: company product cost does not establish company risk.'
            elif cost is None:
                status, warning = 'unavailable', 'Company product cost unavailable.'
            elif not math.isfinite(cost) or cost < 0:
                status, warning = 'invalid', 'Negative or non-finite cost excluded.'
            elif cost == 0:
                status, warning = ('zero_verified', '') if line.product_id.id in verified else ('zero_unverified', 'Zero product cost has not been established as meaningful.')
            known = status == 'known'
            safe_cost = cost if cost is not None and math.isfinite(cost) and cost >= 0 else 0
            raw = qty * safe_cost if known else 0
            vals = {'company_id': journey.company_id.id, 'reconciliation_id': journey.id,
                    'line_id': line.id, 'product_id': line.product_id.id, 'lot_id': line.lot_id.id,
                    'uom_id': line.uom_id.id, 'currency_id': journey.company_id.currency_id.id,
                    'quantity': qty, 'unit_cost': safe_cost, 'raw_value': raw,
                    'value': journey.company_id.currency_id.round(raw), 'cost_status': status,
                    'warning': warning, 'source_revision': journey.source_revision or 'legacy'}
            if status == 'zero_verified':
                vals['cost_basis'] = 'Current company product zero cost explicitly attested by a reconciliation manager'
            signature = digest(vals)
            previous = old.get(line.id)
            if previous and previous.signature == signature:
                if previous.checked_at != now:
                    previous.sudo().write({'checked_at': now})
                continue
            if previous:
                previous.sudo().write({'current': False})
                # The partial unique index is immediate; flush supersession before INSERT.
                previous.flush_recordset(['current'])
            self.sudo().with_context({}).create(dict(vals, signature=signature, captured_at=now,
                checked_at=now, actor_id=self.env.uid, previous_id=previous.id if previous else False))
        stale = self.search([('reconciliation_id', '=', journey.id), ('current', '=', True), ('line_id', 'not in', lines.ids)])
        stale.sudo().write({'current': False})

    def get_totals(self, company_ids):
        """RPC-safe, currency-separated contributions. Never aggregate cases."""
        companies = self.env['res.company'].browse(company_ids).exists()
        for company in companies:
            self.env['gt.transit.engine']._authorize(company)
        self.check_access('read')
        grouped = self.get_breakdown(company_ids)
        totals = []
        for company in companies:
            rows = [row for row in grouped if row['company_id'] == company.id]
            for currency_id in sorted({row['currency_id'] for row in rows} or {company.currency_id.id}):
                selected = [row for row in rows if row['currency_id'] == currency_id]
                timestamps = [row['oldest_checked_at'] for row in selected if row['oldest_checked_at']]
                totals.append({'company_id': company.id, 'currency_id': currency_id,
                    'known_value': sum(row['known_value'] for row in selected),
                    'known_overdue_value': sum(row['known_overdue_value'] for row in selected),
                    'missing_cost_count': sum(row['line_count'] for row in selected if row['cost_status'] in ('unavailable', 'invalid', 'zero_unverified')),
                    'uncertain_count': sum(row['line_count'] for row in selected if row['cost_status'] == 'uncertain'),
                    'excluded_count': sum(row['line_count'] for row in selected if row['cost_status'] == 'third_party'),
                    'oldest_checked_at': min(timestamps, default=False),
                    'domain': [('company_id', '=', company.id), ('currency_id', '=', currency_id), ('current', '=', True)]})
        return totals

    def action_verify_zero(self):
        self.ensure_one()
        self.env['gt.transit.engine']._authorize(self.company_id, self)
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.zero.cost.wizard', 'view_mode': 'form',
            'target': 'new', 'context': {'default_company_id': self.company_id.id, 'default_product_id': self.product_id.id}}

    def get_breakdown(self, company_ids, group_by=None):
        """Restricted, SQL-grouped Phase 5 interface; currencies always remain separate."""
        return self._get_breakdown(company_ids, group_by)

    def _get_breakdown(self, company_ids, group_by=None, journey_domain=None):
        self.check_access('read')
        companies = self.env['res.company'].browse(company_ids).exists()
        for company in companies:
            self.env['gt.transit.engine']._authorize(company)
        allowed = {'source_warehouse_id', 'destination_warehouse_id', 'product_id', 'category_id',
                   'deadline_status', 'aging_bucket', 'physical_status', 'reconciliation_id'}
        if not isinstance(group_by or [], list) or set(group_by or []) - allowed:
            raise ValidationError('Select supported exposure grouping fields.')
        groups = ['company_id', 'currency_id', 'cost_status'] + list(dict.fromkeys(group_by or []))
        domain = [('company_id', 'in', companies.ids), ('current', '=', True)]
        if journey_domain is not None:
            domain.append(('reconciliation_id', 'any', journey_domain))
        rows = self._read_group(domain, groups,
            ['raw_value:sum', 'definitely_overdue_value:sum', '__count', 'checked_at:min', 'captured_at:min'])
        result = []
        for row in rows:
            values = {name: value.id if isinstance(value, models.BaseModel) else value for name, value in zip(groups, row)}
            currency = row[1]
            values.update(known_value=currency.round(row[-5]), known_overdue_value=currency.round(row[-4]),
                line_count=row[-3], oldest_checked_at=row[-2], oldest_captured_at=row[-1])
            result.append(values)
        return result

    def _dashboard_totals(self, company_id, journey_domain):
        rows = self._get_breakdown([company_id], journey_domain=journey_domain)
        return self._totals_from_rows(company_id, rows)

    def _totals_from_rows(self, company_id, rows):
        company = self.env['res.company'].browse(company_id)
        result = []
        for currency_id in sorted({r['currency_id'] for r in rows} or {company.currency_id.id}):
            selected = [r for r in rows if r['currency_id'] == currency_id]
            currency = self.env['res.currency'].browse(currency_id)
            result.append({'company_id': company_id, 'currency_id': currency_id, 'currency': currency.name,
                'known_value': sum(r['known_value'] for r in selected),
                'known_overdue_value': sum(r['known_overdue_value'] for r in selected),
                'missing_cost_count': sum(r['line_count'] for r in selected if r['cost_status'] in ('unavailable', 'invalid', 'zero_unverified')),
                'uncertain_count': sum(r['line_count'] for r in selected if r['cost_status'] == 'uncertain'),
                'excluded_count': sum(r['line_count'] for r in selected if r['cost_status'] == 'third_party'),
                'oldest_checked_at': min((r['oldest_checked_at'] for r in selected if r['oldest_checked_at']), default=False),
                'oldest_captured_at': min((r['oldest_captured_at'] for r in selected if r['oldest_captured_at']), default=False),
                'cost_basis': 'Current company product reference-UoM cost at calculation time'})
        return result


class Attestation(models.Model):
    _name = 'gt.transit.cost.attestation'
    _description = 'Restricted explicit zero cost declaration'
    _inherit = 'gt.transit.protected'
    company_id = fields.Many2one('res.company', required=True, index=True)
    product_id = fields.Many2one('product.product', required=True, index=True)
    product_write_at = fields.Datetime(required=True)
    reason = fields.Text(required=True)
    actor_id = fields.Many2one('res.users', required=True)
    captured_at = fields.Datetime(required=True)


class ZeroCostWizard(models.TransientModel):
    _name = 'gt.transit.zero.cost.wizard'
    _description = 'Manager declaration of meaningful zero product cost'
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    product_id = fields.Many2one('product.product', required=True)
    reason = fields.Text(required=True)

    def action_confirm(self):
        self.ensure_one()
        engine = self.env['gt.transit.engine']
        engine._authorize(self.company_id, self.product_id)
        engine._lock(self.company_id)
        product = self.product_id.with_company(self.company_id)
        product.invalidate_recordset()
        if product.standard_price != 0 or len((self.reason or '').strip()) < 10:
            raise ValidationError('Only a current zero cost can be declared; provide a meaningful justification (at least ten characters).')
        self.env['gt.transit.cost.attestation'].sudo().with_context({}).create({
            'company_id': self.company_id.id, 'product_id': product.id, 'product_write_at': product.write_date,
            'actor_id': self.env.uid, 'reason': self.reason, 'captured_at': fields.Datetime.now()})
        return {'type': 'ir.actions.act_window_close'}


class Journey(models.Model):
    _inherit = 'gt.transit.reconciliation'
    exposure_ids = fields.One2many('gt.transit.exposure', 'reconciliation_id', groups='gt_stock_transit_reconciliation.group_manager')

    def action_refresh_exposure(self):
        for journey in self.sorted(lambda r: (r.company_id.id, r.id)):
            journey.action_refresh()
        return True

    def action_exposure(self):
        self.ensure_one()
        self.env['gt.transit.engine']._authorize(self.company_id, self)
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.transit.exposure',
                'view_mode': 'list,form', 'domain': [('reconciliation_id', '=', self.id)]}


class Engine(models.AbstractModel):
    _inherit = 'gt.transit.engine'

    def _calculate(self, journey, moves, dispatches, graph_anchors):
        result = super()._calculate(journey, moves, dispatches, graph_anchors)
        self.env['gt.transit.exposure']._refresh(journey)
        if journey.deadline_status != 'no_policy' or not any(line.outstanding > 0 for line in journey.line_ids):
            self.env['gt.transit.notice']._close(journey, 'missing_route_configuration')
        now = fields.Datetime.now()
        if journey.last_successful_refresh != now:
            journey.sudo().write({'last_successful_refresh': now})
        return result
