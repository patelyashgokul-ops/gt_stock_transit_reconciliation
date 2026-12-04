# Installation

Use a functioning Odoo 20 Community server with its supported Python/PostgreSQL dependencies, standard Inventory and Discuss/Mail. Use the server's supported asset toolchain and a patched-Qt wkhtmltopdf installation for PDF printing. This addon adds no third-party Python dependency. Enterprise-only components and external services are not required.

Back up the database and filestore before deployment. Extract the addon into an addons directory: the directory named `gt_stock_transit_reconciliation` must directly contain `__manifest__.py`. Add its parent directory to the server's addons path, restart Odoo, update the Apps list and install Stock Transit Reconciliation. Avoid multiple copies on the addons path. Installation does not create demonstration stock transfers or scan historical transactions automatically.

Assign authorized users the Stock Transit Reconciliation User or Manager access from user administration. Investigators require the User role; configuration, synchronization, financial estimates and review require Manager privileges. At least two separate authorized people are required when a manager submits a proposal: a submitter cannot review their own proposal.

After installation follow [configuration](configuration.md). Validate an ordinary supported transfer in a test company before importing historical work. Updates use Odoo's normal module update on a backed-up, tested database. This is the initial commercial version; no migration from a previously published version is claimed. Development versions numbered above this release require a separately reviewed transition; do not force a database version downgrade.

Uninstallation removes addon-owned reconciliation, case, evidence metadata, approval/audit/cost history, configuration, menus and schedules. Do not assume history or registered attachments will survive. Export required records and retain a database/filestore backup first. Standard stock records are business inputs and must remain intact. Reinstallation initializes new addon configuration and does not recover deleted investigation history.
