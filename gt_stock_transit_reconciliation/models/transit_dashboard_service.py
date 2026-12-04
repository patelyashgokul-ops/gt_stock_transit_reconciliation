"""Authorized read-only projections of engine snapshots. No stock processing."""
from datetime import timedelta
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain
from .transit_exposure import MISSING_COST_STATUSES

GROUP = 'gt_stock_transit_reconciliation.'
ACTIVE_CASES = ['open', 'investigating', 'pending_approval', 'rejected', 'reopened']


class Line(models.Model):
    _inherit = 'gt.transit.reconciliation.line'
    dashboard_active = fields.Boolean(compute='_compute_dashboard_active', store=True, index=True)
    category_id = fields.Many2one(related='product_id.categ_id', store=True, index=True)
    source_warehouse_id = fields.Many2one(related='reconciliation_id.source_warehouse_id', store=True, index=True)
    destination_warehouse_id = fields.Many2one(related='reconciliation_id.destination_warehouse_id', store=True, index=True)
    physical_status = fields.Selection(related='reconciliation_id.physical_status', store=True, index=True)
    deadline_status = fields.Selection(related='reconciliation_id.deadline_status', store=True, index=True)
    aging_bucket = fields.Selection(related='reconciliation_id.aging_bucket', store=True, index=True)
    responsible_id = fields.Many2one(related='reconciliation_id.responsible_id', store=True)
    exposure_snapshot_ids = fields.One2many('gt.transit.exposure', 'line_id', groups=GROUP + 'group_manager')

    @api.depends('gross_dispatched', 'dispatch_reversals', 'gross_received', 'receipt_reversals', 'ambiguous', 'invalid_source', 'uom_id')
    def _compute_dashboard_active(self):
        for line in self:
            line.dashboard_active = line.ambiguous or line.invalid_source or line.uom_id.compare(line.outstanding, 0) > 0


class Dashboard(models.AbstractModel):
    _name = 'gt.transit.dashboard.service'
    _description = 'Transit control center snapshots'

    def _scope(self, filters=None):
        self.env['gt.transit.reconciliation'].check_access('read')
        if not self.env.user.has_group(GROUP + 'group_user'):
            raise AccessError(_('Transit reconciliation access is required.'))
        if filters is not None and not isinstance(filters, dict):
            raise ValidationError(_('Select supported dashboard filters.'))
        filters = filters or {}
        allowed = {'company_id', 'source_warehouse_id', 'destination_warehouse_id', 'transit_location_id',
                   'product_id', 'category_id', 'date_from', 'date_to', 'physical_status', 'deadline_status',
                   'case_status', 'responsible_id'}
        if not isinstance(filters, dict) or set(filters) - allowed:
            raise ValidationError(_('Select supported dashboard filters.'))
        if 'company_id' in filters and (type(filters['company_id']) is not int or filters['company_id'] not in self.env.companies.ids):
            raise AccessError(_('Select an allowed company.'))
        clean = {k: v for k, v in filters.items() if v not in (False, None, '')}
        company_id = clean.get('company_id', self.env.company.id)
        if type(company_id) is not int or company_id not in self.env.companies.ids:
            raise AccessError(_('Select an allowed company.'))
        clean['company_id'] = company_id
        domain = [('company_id', '=', company_id)]
        choices = {'source_warehouse_id': 'stock.warehouse', 'destination_warehouse_id': 'stock.warehouse',
                   'transit_location_id': 'stock.location', 'product_id': 'product.product',
                   'category_id': 'product.category', 'responsible_id': 'res.users'}
        for key, model in choices.items():
            if key not in clean:
                continue
            if type(clean[key]) is not int or clean[key] <= 0:
                raise ValidationError(_('Select a valid filter record.'))
            record = self.env[model].browse(clean[key]).exists()
            if not record:
                raise ValidationError(_('The selected filter no longer exists.'))
            try:
                record.check_access('read')
            except AccessError:
                raise AccessError(_('The selected filter is unavailable for your access.')) from None
            if 'company_id' in record._fields and key != 'responsible_id' and record.company_id and record.company_id.id != company_id:
                raise AccessError(_('Filter records must belong to the selected company.'))
            if key == 'responsible_id' and company_id not in record.company_ids.ids:
                raise AccessError(_('Select an investigator authorized for this company.'))
            if key == 'transit_location_id' and record.usage != 'transit':
                raise ValidationError(_('Select a transit location.'))
            field = {'product_id': 'line_ids.product_id', 'category_id': 'line_ids.product_id.categ_id',
                     'responsible_id': 'discrepancy_ids.responsible_id'}.get(key, key)
            domain.append((field, '=', record.id))
        for key, field, model in [('physical_status', 'physical_status', 'gt.transit.reconciliation'),
                                  ('deadline_status', 'deadline_status', 'gt.transit.reconciliation'),
                                  ('case_status', 'status', 'gt.transit.discrepancy')]:
            if key in clean:
                if not isinstance(clean[key], str) or clean[key] not in dict(self.env[model]._fields[field]._description_selection(self.env)):
                    raise ValidationError(_('Select a supported status.'))
                domain.append(('discrepancy_ids.status' if key == 'case_status' else field, '=', clean[key]))
        for key, operator in [('date_from', '>='), ('date_to', '<')]:
            if key in clean:
                try:
                    date = fields.Date.to_date(clean[key])
                    if not isinstance(clean[key], str) or len(clean[key]) != 10 or not date:
                        raise ValueError()
                except (ValueError, TypeError):
                    raise ValidationError(_('Use an ISO dispatch date (YYYY-MM-DD).'))
                # UTC completed dispatch cohort; receipts are deliberately not date filtered.
                domain.append(('move_link_ids', 'any', [('active', '=', True), ('contribution_type', '=', 'dispatch'),
                    ('movement_at', operator, fields.Datetime.to_string(date + timedelta(days=1) if key == 'date_to' else date))]))
        if clean.get('date_from') and clean.get('date_to') and clean['date_from'] > clean['date_to']:
            raise ValidationError(_('Dispatch start must precede the end date.'))
        if clean.get('date_from') and clean.get('date_to'):
            domain = [d for d in domain if d[0] != 'move_link_ids']
            domain.append(('move_link_ids', 'any', [('active', '=', True), ('contribution_type', '=', 'dispatch'),
                ('movement_at', '>=', clean['date_from']), ('movement_at', '<', fields.Datetime.to_string(fields.Date.to_date(clean['date_to']) + timedelta(days=1)))]))
        return clean, domain

    def _metrics(self):
        active = [('line_ids', 'any', [('dashboard_active', '=', True)])]
        return {'total': [], 'active': active,
            'matched': [('physical_status', '=', 'matched'), ('line_ids', 'not any', ['|', ('ambiguous', '=', True), ('invalid_source', '=', True)])],
            'partial': [('physical_status', '=', 'partially_received')], 'overdue': [('deadline_status', '=', 'overdue')],
            'possibly_overdue': [('deadline_status', '=', 'possibly_overdue')],
            'difference': [('physical_status', '=', 'difference_detected')], 'unmatched': [('physical_status', '=', 'unmatched')]}

    def _labels(self):
        return {'total': _('Total reconciliations · journeys'), 'active': _('Active transit · journeys'),
            'matched': _('Matched · journeys'), 'partial': _('Partially received · journeys'),
            'overdue': _('Definitely overdue · journeys'), 'possibly_overdue': _('Possibly overdue · journeys'),
            'difference': _('Differences detected · journeys'), 'unmatched': _('Unmatched · journeys'),
            'open_cases': _('Open discrepancy cases'), 'pending': _('Pending approvals · cases')}

    @api.model
    def get_options(self, company_id=None):
        if company_id is not None and type(company_id) is not int:
            raise ValidationError(_('Select a valid company.'))
        clean, domain = self._scope({'company_id': company_id} if company_id is not None else {})
        company_id = clean['company_id']
        def options(model, scope):
            return self.env[model].search_read(scope, ['display_name'], limit=200)
        return {'company_id': company_id, 'companies': options('res.company', [('id', 'in', self.env.companies.ids)]),
            'warehouses': options('stock.warehouse', [('company_id', '=', company_id)]),
            'locations': options('stock.location', [('usage', '=', 'transit'), ('company_id', 'in', [False, company_id])]),
            'products': options('product.product', [('company_id', 'in', [False, company_id])]),
            'categories': options('product.category', []),
            'investigators': options('res.users', [('company_ids', 'in', company_id), ('share', '=', False)]),
            'physical': self.env['gt.transit.reconciliation']._fields['physical_status']._description_selection(self.env),
            'deadlines': self.env['gt.transit.reconciliation']._fields['deadline_status']._description_selection(self.env),
            'cases': self.env['gt.transit.discrepancy']._fields['status']._description_selection(self.env)}

    def _case_domain(self, clean, domain):
        result = [('reconciliation_id', 'any', domain)]
        for key, field in [('case_status', 'status'), ('responsible_id', 'responsible_id')]:
            if key in clean:
                result.append((field, '=', clean[key]))
        return result

    @api.model
    def get_dashboard(self, filters=None):
        clean, domain = self._scope(filters)
        journey = self.env['gt.transit.reconciliation']
        cases = self.env['gt.transit.discrepancy']
        case_domain = self._case_domain(clean, domain)
        metrics = self._metrics()
        kpis = {key: journey.search_count(domain + extra) for key, extra in metrics.items()}
        kpis.update(open_cases=cases.search_count(case_domain + [('status', 'in', ACTIVE_CASES)]),
                    pending=cases.search_count(case_domain + [('status', '=', 'pending_approval'), ('current_proposal_id.decision', '=', 'pending')]))
        age_rows = dict(journey._read_group(domain + metrics['active'], ['aging_bucket'], ['__count']))
        aging = [{'key': key, 'label': label, 'count': age_rows.get(key, 0) + (age_rows.get(False, 0) if key == 'unknown' else 0)}
                 for key, label in journey._fields['aging_bucket']._description_selection(self.env)]
        for row in aging:
            row['percent'] = round(100 * row['count'] / kpis['active'], 1) if kpis['active'] else 0
        # Group counts only; never read historical product lines into the browser.
        routes = {}
        for key, extra in dict(metrics, on_time=[('deadline_status', '=', 'completed_on_time')],
                               late=[('deadline_status', '=', 'completed_late')], uncertain=[('deadline_status', '=', 'completion_uncertain')]).items():
            for source, dest, count in journey._read_group(domain + extra, ['source_warehouse_id', 'destination_warehouse_id'], ['__count']):
                route = routes.setdefault((source.id, dest.id), {'source_id': source.id, 'destination_id': dest.id,
                    'source': source.display_name or _('Unknown'), 'destination': dest.display_name or _('Unknown')})
                route[key] = count
        for source, dest, count in cases._read_group(case_domain + [('status', 'in', ACTIVE_CASES)], ['source_warehouse_id', 'destination_warehouse_id'], ['__count']):
            if (source.id, dest.id) in routes:
                routes[source.id, dest.id]['open_cases'] = count
        for route in routes.values():
            denominator = route.get('on_time', 0) + route.get('late', 0)
            route['on_time_rate'] = round(100 * route.get('on_time', 0) / denominator, 1) if denominator else None
            route['excluded'] = max(route.get('matched', 0) - denominator - route.get('uncertain', 0), 0)
        active_cases = case_domain + [('status', 'in', ACTIVE_CASES)]
        categories = [{'key': key, 'label': dict(cases._fields['discrepancy_type']._description_selection(self.env))[key], 'count': count}
            for key, count in cases._read_group(active_cases, ['discrepancy_type'], ['__count'])]
        states = [{'key': key, 'count': count} for key, count in cases._read_group(case_domain, ['status'], ['__count'])]
        workload = {}
        for key, extra in {'active': [], 'high': [('severity', 'in', ['high', 'critical'])],
                           'overdue': [('investigation_due', '<', fields.Date.today())],
                           'pending': [('status', '=', 'pending_approval')], 'reopened': [('status', '=', 'reopened')]}.items():
            for user, count, oldest in cases._read_group(active_cases + extra, ['responsible_id'], ['__count', 'reported_at:min']):
                row = workload.setdefault(user.id, {'id': user.id, 'name': user.display_name or _('Unassigned'), 'oldest': oldest})
                row[key] = count
        # Ordered bounded searches; a journey occurs once. No financial ranking assumptions.
        attention = journey.browse()
        priorities = [metrics['unmatched'] + [], metrics['difference'], metrics['overdue'],
                      [('discrepancy_ids', 'any', [('status', 'in', ACTIVE_CASES), ('severity', 'in', ['high', 'critical'])])],
                      metrics['possibly_overdue'], [('deadline_status', '=', 'approaching')], metrics['active'],
                      [('discrepancy_ids', 'any', [('status', 'in', ACTIVE_CASES)])]]
        for extra in priorities:
            if len(attention) >= 30:
                break
            attention |= journey.search(domain + extra + [('id', 'not in', attention.ids)], order='oldest_outstanding_at, id', limit=30-len(attention))
        attention_rows = attention.read(['name', 'source_warehouse_id', 'destination_warehouse_id', 'physical_status', 'deadline_status',
            'age_hours', 'oldest_outstanding_at', 'open_case_count', 'responsible_id', 'aging_warning', 'sync_warning'])
        freshness = journey._read_group(domain, [], ['aging_calculated_at:min', 'last_successful_refresh:max', '__count'])[0]
        missing_age = journey.search_count(domain + [('aging_calculated_at', '=', False)])
        health = self.env['gt.transit.batch'].get_operational_summary([clean['company_id']])[0]
        cutoff = fields.Datetime.now() - timedelta(hours=2)
        stale = bool(freshness[2] and (not freshness[0] or missing_age or freshness[0] < cutoff))
        company_missing_age = journey.search_count([('company_id', '=', clean['company_id']), ('aging_calculated_at', '=', False)])
        company_stale = company_missing_age or not health['oldest_aging_snapshot'] or health['oldest_aging_snapshot'] < cutoff
        state = 'failure' if health['failed_work_count'] else 'processing' if health['pending_work_count'] else 'no_sync' if not health['latest_successful_refresh'] else 'stale' if company_stale else 'warning' if health['warning_count'] else 'healthy'
        manager = self.env.user.has_group(GROUP + 'group_manager')
        result = {'filters': clean, 'kpis': kpis, 'kpi_labels': self._labels(), 'aging': aging, 'routes': list(routes.values())[:200],
            'routes_truncated': len(routes) > 200, 'categories': categories, 'case_states': states, 'workload': list(workload.values()),
            'attention': attention_rows, 'calculated_at': fields.Datetime.now(), 'oldest_aging_snapshot': freshness[0],
            'aging_missing_count': missing_age, 'stale': bool(stale), 'capabilities': {'financial': manager, 'administration': manager},
            'health': {'state': state, 'last_success': health['latest_successful_refresh'], 'pending': health['pending_work_count'],
                       'failed': health['failed_work_count'], 'warnings': health['warning_count'], 'scope': _('Entire selected company')},
            'warnings': [_('Current snapshots for selected completed dispatches; related receipts are included regardless of receipt date.')],
            'aging_population': kpis['active']}
        if manager:
            exposure = self.env['gt.transit.exposure']
            coverage = exposure._missing_snapshot_coverage(domain)
            result['financial_coverage'] = {'missing_snapshot_lines': sum(row['count'] for row in coverage)}
            missing_by_journey = {row['journey_id']: row['count'] for row in coverage}
            missing_by_route = {}
            for row in coverage:
                route_key = (row['source_id'], row['destination_id'])
                missing_by_route[route_key] = missing_by_route.get(route_key, 0) + row['count']
            result['financial'] = exposure._dashboard_totals(clean['company_id'], domain)
            route_exposure = {}
            for row in exposure._get_breakdown([clean['company_id']], ['source_warehouse_id', 'destination_warehouse_id'], journey_domain=domain):
                route_exposure.setdefault((row['source_warehouse_id'], row['destination_warehouse_id']), []).append(row)
            for route in result['routes']:
                route['financial'] = exposure._totals_from_rows(clean['company_id'], route_exposure.get((route['source_id'], route['destination_id']), []))
                route['missing_exposure_snapshots'] = missing_by_route.get((route['source_id'], route['destination_id']), 0)
            attention_exposure = {}
            for row in exposure._get_breakdown([clean['company_id']], ['reconciliation_id'], journey_domain=domain + [('id', 'in', attention.ids)]):
                attention_exposure.setdefault(row['reconciliation_id'], []).append(row)
            for row in result['attention']:
                row['financial'] = exposure._totals_from_rows(clean['company_id'], attention_exposure.get(row['id'], []))
                row['missing_exposure_snapshots'] = missing_by_journey.get(row['id'], 0)
            result['synchronization'] = [{'state': state, 'count': count} for state, count in self.env['gt.transit.sync.job']._read_group([('company_id', '=', clean['company_id'])], ['state'], ['__count'])]
        return result

    @api.model
    def get_action(self, operation, filters=None, key=None, source_id=None, destination_id=None):
        clean, domain = self._scope(filters)
        if not isinstance(operation, str):
            raise ValidationError(_('Select a supported dashboard operation.'))
        model = 'gt.transit.reconciliation'
        if operation in self._metrics():
            domain += self._metrics()[operation]
        elif operation == 'aging':
            if not isinstance(key, str) or key not in dict(self.env[model]._fields['aging_bucket']._description_selection(self.env)):
                raise ValidationError(_('Select a supported aging bucket.'))
            domain += self._metrics()['active'] + ([('aging_bucket', 'in', [False, 'unknown'])] if key == 'unknown' else [('aging_bucket', '=', key)])
        elif operation in ('open_cases', 'pending', 'category', 'investigator'):
            model = 'gt.transit.discrepancy'
            domain = self._case_domain(clean, domain) + [('status', 'in', ACTIVE_CASES)]
            if operation == 'pending':
                domain += [('status', '=', 'pending_approval'), ('current_proposal_id.decision', '=', 'pending')]
            elif operation == 'category':
                if not isinstance(key, str) or key not in dict(self.env[model]._fields['discrepancy_type']._description_selection(self.env)):
                    raise ValidationError(_('Select a supported discrepancy category.'))
                domain.append(('discrepancy_type', '=', key))
            elif operation == 'investigator':
                if key is not False and (type(key) is not int or key < 1):
                    raise ValidationError(_('Select an investigator.'))
                domain.append(('responsible_id', '=', key))
        elif operation in ('financial', 'financial_overdue', 'financial_missing'):
            self.env['gt.transit.engine']._authorize(self.env['res.company'].browse(clean['company_id']))
            model = 'gt.transit.exposure'
            domain = [('current', '=', True), ('reconciliation_id', 'any', domain)]
            if operation == 'financial_overdue':
                domain.append(('definitely_overdue_value', '>', 0))
            elif operation == 'financial_missing':
                domain.append(('cost_status', 'in', MISSING_COST_STATUSES))
        elif operation != 'attention':
            raise ValidationError(_('Select a supported dashboard operation.'))
        if source_id is not None or destination_id is not None:
            if model != 'gt.transit.reconciliation' or any(value is not False and (type(value) is not int or value < 1) for value in (source_id, destination_id)):
                raise ValidationError(_('Select a supported route.'))
            self._scope(dict(clean, source_warehouse_id=source_id, destination_warehouse_id=destination_id))
            domain += [('source_warehouse_id', '=', source_id), ('destination_warehouse_id', '=', destination_id)]
        if operation == 'attention':
            domain = list(Domain(domain) & Domain.OR([Domain(v) for v in [self._metrics()['active'], self._metrics()['difference'], self._metrics()['unmatched'], [('discrepancy_ids.status', 'in', ACTIVE_CASES)]]]))
        return {'type': 'ir.actions.act_window', 'name': _('Transit detail'), 'res_model': model,
                'views': [(False, 'list'), (False, 'form')], 'domain': domain, 'context': {'create': False}}
