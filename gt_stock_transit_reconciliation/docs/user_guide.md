# Stock Transit Reconciliation — user guide

Golok Technology · Odoo 20 Community · OPL-1 · Support: patelyash.gokul@gmail.com

This addon observes completed, attributable stock movements between different warehouses through an eligible shared or same-company transit location. It reports current physical facts and administrative investigations. It does not perform stock corrections or accounting postings.

## Installation and access

Use the configured custom addons path of your Odoo 20 Community installation and update the Apps list. Install Stock Transit Reconciliation with its declared standard `stock` and `mail` dependencies. A working native Odoo PDF engine is required for PDF output. Use an isolated database to validate your configuration before enabling automation. No demonstration stock transactions are installed by default.

Assign the Transit Reconciliation user group for operational reading and authorized investigation work. Assign the manager group for route configuration, manual synchronization, historical processing, assignment, review, financial estimates and summary reports. Company access and the active allowed-company context restrict both roles. Approval requires a different authorized manager from the investigator/submitting actor; there is no single-person approval bypass.

## Configure a route and standard transfers

Open Inventory → Transit Reconciliation → Configuration → Transit Route Policies. Select one company, two different warehouses and an eligible transit location. Enter expected duration and warning duration. Configure the responsible investigator and optional automatic case creation as appropriate. Existing dispatch commitments retain their captured policy; editing a policy does not silently rewrite them. Managers can use the justified deadline revision workflow where needed.

Create and validate the dispatch and receipt through standard Odoo inventory workflows. The physical dispatch boundary is internal-to-transit; receipt is transit-to-destination. Preserve the native movement links between stages and backorders. The engine uses completed move-line facts and product reference UoMs, with separate product/lot/serial/owner identities. Single-step internal transfers, planned quantities, drafts and reservations do not prove physical transit. Matching never guesses from a name, product, date or equal quantity. Use authorized manual attribution when the documented linkage is ambiguous.

## Enable synchronization and recover work

Open Configuration → Automation Settings for the intended company. Company configurations start disabled. The Odoo administrator must grant intended companies to the provided Transit Automation Service user, retain it as the scheduled action execution user and enable processing. Incremental polling is scheduled every 15 minutes by default, aging/cost monitoring hourly and reminders daily. Scheduling and queue backlog introduce latency; it is not live tracking.

Use Administration → Historical Synchronization for older transfers. Select company, route and completed dispatch date range. Preview is bounded and does not create reconciliation records; execution recalculates the complete attributable journey, including related receipt history. Repeating processing should reuse records. Installation does not scan all historical stock.

Administration → Synchronization Work, Failed Synchronizations, Synchronization History and Historical Runs show pending, retry and failed work. Read sanitized messages, correct configuration or source linkage through appropriate standard workflows, then use the authorized retry/request controls. A disconnected or expired service account, unavailable company access, ambiguous source or graph limits may require administrator action or narrower processing. Do not use direct database changes to force matches. Dashboard Refresh reloads snapshots and does not execute a historical scan.

## Interpret reconciliation and aging

All Reconciliations provides the current product and tracking facts. Gross dispatch/receipt and their reversals produce net facts through the engine. Outstanding and excess remain separate; an excess on one lot does not erase a shortage on another. Canceling a backorder never erases an actual completed dispatch.

Matched means attributable physical contributions reconcile. Partially received retains outstanding stock. Differences detected or unmatched require examination of actual facts and attribution warnings. Investigation status is separate: an administrative resolution never fabricates a receipt or decreases physical outstanding stock.

Overdue means available evidence establishes definite delay; Possibly overdue means a delay is possible but not established. Missing policies or uncertain completion remain explicitly uncertain. Aging snapshots show their calculation time. The dashboard classifies each active journey once using the oldest reliably attributable outstanding dispatch, with an unknown/uncertain bucket when required. Stored data older than two hours is labeled stale; synchronization health also shows pending and failed source coverage.

## Investigate, attach evidence and request review

Open Discrepancy Cases or a reconciliation's Cases action. Managers assign the responsible investigator. The assigned user starts investigation, records root cause and notes, selects a reason and resolution type, and supplies the proposed scope. Damage reports describe a condition without reducing received quantity. Source-generated quantities remain engine facts.

Upload a private, nonempty file through the case's native attachment control. Click Register Evidence, select that case attachment, enter its category and description, then save the evidence record. The evidence list is read-only; registration uses the protected evidence form. Evidence is versioned; do not replace protected file contents. Withdraw a pending proposal before changing evidence, or reopen a resolved case through the authorized workflow. Required evidence and meaningful explanations are validated before submission.

Submit the proposal for independent review. Another authorized manager reviews the protected submitted snapshot, approved scope and evidence, then approves or rejects with the required explanation. Rejected work retains unresolved scope. Partial resolution retains residual work. Historical decisions remain traceable with actual reviewer and timestamp.

When late receipts or other material source changes affect an earlier conclusion, refresh/automation updates physical facts and invalidates a pending proposal or reopens the relevant resolved scope. Historical approvals remain visible and may be superseded; they are not current physical evidence. Reports distinguish these states.

## Dashboard filters, estimates, reports and export

Dashboard is the operational entry point. Select company, warehouses, transit, product/category, UTC completed dispatch dates, physical/deadline/case status and investigator, then Apply filters. Reset clears optional restrictions in the selected company. Changing company clears dependent choices and prior data. No default date cutoff hides old outstanding stock. Product/category filters select whole journeys containing that identity; totals describe those journeys. Investigator/state filters also restrict the case sections. Dropdowns show up to 200 accessible choices; native lists provide search for larger catalogs.

Date filters select completed dispatch contributions in an inclusive UTC date range and show their **current** reconciliation status. Attributable receipts outside that range remain included. This is not historical as-of reporting. Click KPI cards, aging bars, route counts or discrepancy categories to open the corresponding authorized records. Journey counts, case counts and exposure-line counts are labeled separately. Categories may overlap. Company-wide synchronization health is deliberately broader than a filtered dispatch cohort.

Managers see known estimated outstanding stock value using current company-specific product reference-UoM cost at calculation time. Known overdue value is a conservative subset, never an additional amount. Company/currency groups remain separate. Unavailable/invalid/unverified-zero cost, uncertain attribution and third-party ownership are disclosed; stored zero for an unavailable estimate does not establish zero risk. Explicit zero cost requires a manager declaration tied to the product version. Lines without a current exposure snapshot are identified separately as incomplete coverage; refresh exposure through the authorized workflow before relying on a total. Each financial card opens its precise underlying exposure records, including the overdue and unavailable-cost subsets. These are estimates, not confirmed loss, accounting valuation or dispatch-date costs.

Use Print on a reconciliation for the operational statement, or on a case for the investigation report. The individual statement defaults to operational content. Reporting → Transit Summary Report is manager-authorized and offers an explicit optional financial section. Summary-only is the default; detailed output allows up to 200 journeys. Statements allow at most 100 documents and 2,000 total product lines. Narrow filters if a request exceeds those limits. Reports render fresh and do not cache sensitive PDF attachments.

Reconciliation Analysis and Discrepancy Analysis provide native graph/pivot/list views with record counts. Financial Exposure provides a manager-only list and safe currency-separated summaries instead of cross-currency pivot totals. Use standard Odoo list export for visible authorized records. Include stable references, company, route, product, lot/serial, reference UoM, timestamps and currency for monetary fields. Exports describe the current reconciliation snapshot and their visible native search scope; native search does not implicitly inherit a prior dashboard scope. Incompatible product quantities must not be treated as a grand total.

## Supported boundaries

Unsupported: cross-company reconciliation, GPS tracking, automatic stock write-offs, automatic accounting entries, exact historical accounting valuation, automatic currency consolidation, transporter APIs, guessed attribution and historical as-of-date reconstruction. Processing has bounded graph/batch limits and polling latency; large requests may need narrower cohorts. Investigations and approvals never validate transfers, scrap stock, adjust quants or post journal entries. Standard authorized inventory operations continue to change stock normally.

For recovery questions include the reconciliation reference, selected company, sanitized warning and snapshot timestamps. Send no passwords or private customer attachments to support without an approved process. Contact patelyash.gokul@gmail.com.

This is the initial commercial version; no previously published version is established. Keep a verified database and filestore backup before any module update, and validate populated updates in an isolated database. Earlier development phase versions and reporting migration evidence are preserved for development provenance; they do not establish a supported downgrade into this commercial version.
