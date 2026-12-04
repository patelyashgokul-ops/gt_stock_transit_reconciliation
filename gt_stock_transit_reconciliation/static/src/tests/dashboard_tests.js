import { expect, test } from "@odoo/hoot";
import { TransitDashboard } from "@gt_stock_transit_reconciliation/dashboard/transit_dashboard";

test("a newer filter response wins over a delayed response", async () => {
    let resolveFirst;
    const deferred = new Promise((resolve) => { resolveFirst = resolve; });
    let count = 0;
    const dashboard = { sequence: 0, state: { filters: { company_id: 1 } },
        orm: { call: () => ++count === 1 ? deferred : Promise.resolve({ filters: { company_id: 2 } }) } };
    const old = TransitDashboard.prototype.load.call(dashboard);
    dashboard.state.filters = { company_id: 2 };
    await TransitDashboard.prototype.load.call(dashboard);
    resolveFirst({ filters: { company_id: 1 } });
    await old;
    expect(dashboard.state.data.filters.company_id).toBe(2);
    expect(dashboard.state.loading).toBe(false);
});

test("failed requests clear prior data and permit retry", async () => {
    const dashboard = { sequence: 0, state: { filters: {}, data: { private: true } },
        orm: { call: () => Promise.reject(new Error("offline")) } };
    await TransitDashboard.prototype.load.call(dashboard);
    expect(dashboard.state.data).toBe(null);
    expect(Boolean(dashboard.state.error)).toBe(true);
    expect(dashboard.state.loading).toBe(false);
});
