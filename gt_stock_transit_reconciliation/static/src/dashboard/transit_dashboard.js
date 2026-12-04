import { Component, onWillStart, onWillDestroy, proxy, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService, useBus } from "@web/core/utils/hooks";
import { userBus, user } from "@web/core/user";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";
import { _t } from "@web/core/l10n/translation";
import { formatDateTime, deserializeDateTime } from "@web/core/l10n/dates";
import { formatMonetary } from "@web/views/fields/formatters";

export class TransitDashboard extends Component {
    static template = "gt_transit.Dashboard";
    props = useProps({ ...standardActionServiceProps });
    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.sequence = 0;
        this.state = proxy({ loading: true, error: false, data: null, options: null, filters: {}, sort: "total" });
        this.cards = [
            ["total", _t("Total reconciliations"), "fa-exchange"],
            ["active", _t("Active transit journeys"), "fa-truck"],
            ["matched", _t("Matched journeys"), "fa-check-circle"],
            ["partial", _t("Partially received journeys"), "fa-adjust"],
            ["overdue", _t("Overdue journeys"), "fa-clock-o"],
            ["possibly_overdue", _t("Possibly overdue journeys"), "fa-question-circle"],
            ["difference", _t("Journeys with differences"), "fa-exclamation-triangle"],
            ["unmatched", _t("Unmatched journeys"), "fa-unlink"],
            ["open_cases", _t("Open discrepancy cases"), "fa-folder-open"],
            ["pending", _t("Pending approvals · cases"), "fa-user-check"],
        ];
        this.selects = [
            ["source_warehouse_id", _t("Source warehouse"), "warehouses"],
            ["destination_warehouse_id", _t("Destination warehouse"), "warehouses"],
            ["transit_location_id", _t("Transit location"), "locations"],
            ["product_id", _t("Product"), "products"],
            ["category_id", _t("Product category"), "categories"],
            ["responsible_id", _t("Investigator"), "investigators"],
        ];
        this.statusSelects = [["physical_status", _t("Physical status"), "physical"],
            ["deadline_status", _t("Deadline status"), "deadlines"], ["case_status", _t("Case status"), "cases"]];
        onWillStart(() => this.initialize());
        useBus(userBus, "ACTIVE_COMPANIES_CHANGED", () => this.initialize(user.activeCompany.id));
        onWillDestroy(() => { this.sequence++; });
    }
    async initialize(companyId) {
        const sequence = ++this.sequence;
        this.state.data = null;
        this.state.options = null;
        this.state.loading = true;
        this.state.error = false;
        try {
            const options = await this.orm.call("gt.transit.dashboard.service", "get_options", [companyId || null]);
            if (sequence !== this.sequence) return;
            this.state.options = options;
            this.state.filters = { company_id: options.company_id };
            await this.load();
        } catch {
            if (sequence === this.sequence) { this.state.error = _t("Dashboard unavailable. Check your access and retry."); this.state.loading = false; }
        }
    }
    async load() {
        const sequence = ++this.sequence;
        const filters = { ...this.state.filters };
        this.state.loading = true;
        this.state.error = false;
        this.state.data = null;
        try {
            const data = await this.orm.call("gt.transit.dashboard.service", "get_dashboard", [filters]);
            if (sequence === this.sequence) this.state.data = data;
        } catch {
            if (sequence === this.sequence) this.state.error = _t("Could not load this scope. Review filters or retry.");
        } finally {
            if (sequence === this.sequence) this.state.loading = false;
        }
    }
    changeFilter(key, ev) {
        this.sequence++;
        this.state.loading = false;
        this.state.data = null;
        const value = ev.target.value;
        this.state.filters[key] = key.endsWith("_id") ? Number(value) || false : value;
    }
    changeCompany(ev) { return this.initialize(Number(ev.target.value)); }
    reset() { return this.initialize(this.state.filters.company_id); }
    async drill(operation, key = null, route = null) {
        try {
            const result = await this.orm.call("gt.transit.dashboard.service", "get_action", [], {
                operation, filters: { ...this.state.data.filters }, key,
                ...(route ? { source_id: route.source_id, destination_id: route.destination_id } : {}),
            });
            await this.action.doAction(result);
        } catch { this.notification.add(_t("This detail is unavailable for your current access."), { type: "warning" }); }
    }
    openRecord(id) {
        return this.action.doAction({ type: "ir.actions.act_window", res_model: "gt.transit.reconciliation", res_id: id, views: [[false, "form"]] });
    }
    summary() { return this.action.doAction("gt_stock_transit_reconciliation.action_report_wizard"); }
    syncHistory() { return this.action.doAction("gt_stock_transit_reconciliation.action_p4_sync_job"); }
    date(value) { return value ? formatDateTime(deserializeDateTime(value)) : _t("Unavailable"); }
    money(value, currencyId) { return formatMonetary(value, { currencyId }); }
    label(value) {
        const options = this.state.options || {};
        const choice = [...(options.physical || []), ...(options.deadlines || []), ...(options.cases || [])].find(([key]) => key === value);
        return choice?.[1] || ({ healthy: _t("Healthy"), processing: _t("Processing"), stale: _t("Stale data"),
            warning: _t("Business warnings"), failure: _t("Technical failures"), no_sync: _t("No synchronization yet") })[value] || _t("Unknown");
    }
    get routes() {
        return [...(this.state.data?.routes || [])].sort((a, b) => (b[this.state.sort] || 0) - (a[this.state.sort] || 0));
    }
}
registry.category("actions").add("gt_transit_dashboard", TransitDashboard);
