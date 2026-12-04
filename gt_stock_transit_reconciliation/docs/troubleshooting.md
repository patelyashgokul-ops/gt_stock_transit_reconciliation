# Troubleshooting and scope

No reconciliation: verify company access, completed dispatch move lines, internal-to-transit boundaries, linked destination moves and active automation settings. Draft, reserved and unvalidated quantities are not actual dispatch or receipt. Historical work is opt-in. Use authorized manual attribution only after checking actual capacity and providing justification; never infer a relationship solely from names or quantities.

Stale figures: compare snapshot/check timestamps and review pending or failed synchronization work. Correct source/configuration issues through normal Odoo workflows and request retry. Narrow requests that exceed batch, graph or report bounds. Refreshing the dashboard reloads stored facts and does not discover all historical transfers.

Approval refused: a different authorized manager must review. A changed source revision, evidence set or proposal requires a fresh submission. Withdraw a pending proposal before changing evidence. Late receipts can reopen resolved cases while preserving prior decisions. Partial administrative resolution leaves physical outstanding stock unchanged.

Estimate missing: inspect cost status, company, product reference UoM, ownership and attribution warnings. Unverified zero is not proven zero exposure. Refresh the authorized estimate after a cost change; previous meaningful snapshots remain history. Never add currencies together without an external supported conversion process.

PDF unavailable: verify the server's wkhtmltopdf installation, report assets and reachability of its configured internal report URL. Test normal operational printing first. Financial printing requires Manager authorization. Use narrower document ranges for report limits; this addon does not weaken access rules to make a report render.

Unsupported features: GPS/live vehicle tracking; transporter API integrations; automated insurance claims; automatic stock write-offs, inventory adjustments or accounting journal entries; cross-company reconciliation; intercompany settlement; exact historical FIFO/AVCO valuation; historical as-of-date inventory reconstruction; automatic FX consolidation; AI delivery prediction; guaranteed attribution of ambiguous movement chains. Inventory remains the source of physical operations. Estimated outstanding value is an operational estimate, not confirmed financial loss or accounting valuation.

Support: Golok Technology, patelyash.gokul@gmail.com. Include the addon/Odoo version, sanitized error, selected company, reconciliation reference, relevant timestamps and reproducible steps. Do not send passwords, tokens or private customer documents. A demo can be requested at the same address. No email is sent automatically by these instructions.
