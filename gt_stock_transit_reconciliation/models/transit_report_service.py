"""Fresh, bounded reports with independent rendering-time authorization."""
from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError
from odoo.tools.misc import format_amount
from .transit_dashboard_service import GROUP


class ReportService(models.AbstractModel):
    _name = 'gt.transit.report.service'
    _description = 'Authorized transit printing'

    def _format_money(self, value, currency_id):
        return format_amount(self.env, value, self.env['res.currency'].browse(currency_id))

    def _documents(self, model, docids, manager=False):
        if not self.env.user.has_group(GROUP + ('group_manager' if manager else 'group_user')):
            raise AccessError(_('You are not authorized to print this report.'))
        if not isinstance(docids, (list, tuple)) or not docids or len(docids) > 100 or any(type(i) is not int or i < 1 for i in docids):
            raise ValidationError(_('Select between 1 and 100 report records.'))
        docs = self.env[model].browse(docids).exists()
        if len(docs) != len(set(docids)):
            raise AccessError(_('The requested report documents are unavailable for your access.'))
        try:
            docs.check_access('read')
        except AccessError:
            raise AccessError(_('The requested report documents are unavailable for your access.')) from None
        if any(d.company_id not in self.env.companies for d in docs):
            raise AccessError(_('Report documents must belong to allowed companies.'))
        return docs

    def _values(self, model, docids, data):
        if data is not None and not isinstance(data, dict):
            raise ValidationError(_('Use supported report parameters.'))
        docs = self._documents(model, docids)
        manager = self.env.user.has_group(GROUP + 'group_manager')
        requested = (data or {}).get('include_financial') or self.env.context.get('include_financial')
        if requested and not manager:
            raise AccessError(_('Financial reporting requires reconciliation manager access.'))
        financial = {}
        financial_coverage = {}
        if model == 'gt.transit.reconciliation':
            if self.env['gt.transit.reconciliation.line'].search_count([('reconciliation_id', 'in', docs.ids)]) > 2000 or self.env['gt.transit.move.link'].search_count([('reconciliation_id', 'in', docs.ids), ('active', '=', True)]) > 2000:
                raise ValidationError(_('Print fewer documents: a statement supports at most 2,000 product lines.'))
            if manager and requested:
                financial_coverage = {row['journey_id']: row['count'] for row in self.env['gt.transit.exposure']._missing_snapshot_coverage([('id', 'in', docs.ids)])}
                for doc in docs:
                    financial[doc.id] = self.env['gt.transit.exposure']._dashboard_totals(doc.company_id.id, [('id', '=', doc.id)])
        else:
            if self.env['gt.transit.proposal'].search_count([('case_id', 'in', docs.ids)]) + self.env['gt.transit.evidence'].search_count([('case_id', 'in', docs.ids)]) > 2000:
                raise ValidationError(_('Print fewer cases: at most 2,000 proposal and evidence references are supported.'))
            docs.evidence_ids.check_access('read')
            docs.evidence_ids.attachment_id.check_access('read')
            docs.proposal_ids.check_access('read')
        return {'docs': docs, 'doc_ids': docs.ids, 'doc_model': model, 'generated_at': fields.Datetime.now(),
                'financial': financial, 'financial_coverage': financial_coverage,
                'include_financial': bool(manager and requested), 'format_money': self._format_money}


class Statement(models.AbstractModel):
    _name = 'report.gt_stock_transit_reconciliation.statement'
    _description = 'Stock Transit Reconciliation Statement'

    def _get_report_values(self, docids, data=None):
        return self.env['gt.transit.report.service']._values('gt.transit.reconciliation', docids, data)


class Journey(models.Model):
    _inherit = 'gt.transit.reconciliation'

    def action_print_financial_statement(self):
        self.env['gt.transit.report.service']._documents(self._name, self.ids, manager=True)
        return self.env.ref(GROUP + 'action_statement_report').with_context(include_financial=True).report_action(self)


class CaseReport(models.AbstractModel):
    _name = 'report.gt_stock_transit_reconciliation.case_report'
    _description = 'Stock Transit Discrepancy Investigation Report'

    def _get_report_values(self, docids, data=None):
        return self.env['gt.transit.report.service']._values('gt.transit.discrepancy', docids, data)


class ReportWizard(models.TransientModel):
    _name = 'gt.transit.report.wizard'
    _description = 'Current transit dispatch cohort summary'
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    source_warehouse_id = fields.Many2one('stock.warehouse', check_company=True)
    destination_warehouse_id = fields.Many2one('stock.warehouse', check_company=True)
    product_id = fields.Many2one('product.product', check_company=True)
    date_from = fields.Date(help='UTC completed dispatch date, inclusive. Current facts include all attributable receipts.')
    date_to = fields.Date(help='UTC completed dispatch date, inclusive. This is not an historical as-of report.')
    physical_status = fields.Selection(selection=lambda s: s.env['gt.transit.reconciliation']._fields['physical_status']._description_selection(s.env))
    deadline_status = fields.Selection(selection=lambda s: s.env['gt.transit.reconciliation']._fields['deadline_status']._description_selection(s.env))
    case_status = fields.Selection(selection=lambda s: s.env['gt.transit.discrepancy']._fields['status']._description_selection(s.env))
    include_financial = fields.Boolean(groups=GROUP + 'group_manager')
    summary_only = fields.Boolean(default=True, help='Detailed output is limited to 200 journeys. Narrow the cohort for a longer list.')

    @api.onchange('company_id')
    def _onchange_company(self):
        self.source_warehouse_id = False
        self.destination_warehouse_id = False
        if self.product_id.company_id and self.product_id.company_id != self.company_id:
            self.product_id = False

    def _filters(self):
        self.ensure_one()
        self.check_access('read')
        result = {}
        for key in ('company_id', 'source_warehouse_id', 'destination_warehouse_id', 'product_id', 'date_from', 'date_to', 'physical_status', 'deadline_status', 'case_status'):
            value = self[key]
            if value:
                result[key] = value.id if isinstance(value, models.BaseModel) else str(value)
        return result

    def action_print(self):
        self.ensure_one()
        self.env['gt.transit.report.service']._documents(self._name, self.ids, manager=True)
        self.env['gt.transit.dashboard.service']._scope(self._filters())
        return self.env.ref(GROUP + 'action_summary_report').report_action(self)


class Summary(models.AbstractModel):
    _name = 'report.gt_stock_transit_reconciliation.summary'
    _description = 'Current transit summary'

    def _get_report_values(self, docids, data=None):
        wizard = self.env['gt.transit.report.service']._documents('gt.transit.report.wizard', docids, manager=True)
        wizard.ensure_one()
        service = self.env['gt.transit.dashboard.service']
        filters, domain = service._scope(wizard._filters())
        dashboard = service.get_dashboard(filters)
        if not wizard.include_financial:
            dashboard.pop('financial', None)
        docs = self.env['gt.transit.reconciliation'].browse()
        if not wizard.summary_only:
            docs = self.env['gt.transit.reconciliation'].search(domain, limit=201)
            if len(docs) > 200:
                raise ValidationError(_('Use summary-only output or narrow the dispatch cohort to at most 200 journeys.'))
        return {'docs': wizard, 'doc_ids': wizard.ids, 'doc_model': wizard._name, 'dashboard': dashboard,
                'details': docs, 'generated_at': fields.Datetime.now(), 'format_money': self.env['gt.transit.report.service']._format_money}
