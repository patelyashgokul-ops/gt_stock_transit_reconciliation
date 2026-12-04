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

test("switching company clears the previous data before options arrive", async () => {
    let resolveOptions;
    const options = new Promise((resolve) => { resolveOptions = resolve; });
    const dashboard = { sequence: 0, state: { filters: { company_id: 1, product_id: 9 }, data: { company_id: 1 } },
        orm: { call: (_model, method) => method === "get_options" ? options : Promise.resolve({ company_id: 2 }) } };
    dashboard.load = () => TransitDashboard.prototype.load.call(dashboard);
    const pending = TransitDashboard.prototype.initialize.call(dashboard, 2);
    expect(dashboard.state.data).toBe(null);
    expect(dashboard.state.options).toBe(null);
    expect(dashboard.state.loading).toBe(true);
    resolveOptions({ company_id: 2 });
    await pending;
    expect(dashboard.state.filters).toEqual({ company_id: 2 });
    expect(dashboard.state.data.company_id).toBe(2);
});
