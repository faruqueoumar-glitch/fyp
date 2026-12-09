# PharmaAudit OS — Complete System & Workflow Documentation

Welcome to **PharmaAudit OS**, an enterprise pharmaceutical inventory management, FEFO dispensing, EOQ/ROP optimization, and audit compliance system built for hospital and clinical pharmacies.

---

## 📌 Executive Summary & Key Workflows

### What Happens When You Click "+ Draft PO" or "+ Auto PO"?
When you click **"+ Draft PO"** on an ROP Alert card (on the Dashboard) or **"+ Auto PO"** (in the Stock Catalog):
1. **Automated Trigger**: The system checks if the medication has a configured supplier.
2. **EOQ Calculation**: It retrieves the drug's calculated **Economic Order Quantity (EOQ)** recommendation ($EOQ = \sqrt{\frac{2DS}{H}}$).
3. **PO Creation**: A new **Purchase Order (PO)** is automatically generated in `DRAFT` status and assigned to the medication's primary supplier, with the order quantity set to the recommended EOQ.
4. **Audit Logging**: An immutable audit record (`PO_CREATE`) is written to the cryptographic audit trail.
5. **Real-Time Broadcast**: A real-time notification (`Draft PO Generated`) is broadcast to all users via the Notification Bell and toast widget.
6. **Approval Workflow**: The Draft PO appears in **Purchase Orders (EOQ)** (`/orders/`). Users with the **Inventory Manager** or **Administrator** role can review the PO and click **"Approve PO"**, which transitions the order status to `APPROVED` and notifies the team.

---

## 🧭 Navigation & Sidebar Modules

The left sidebar navigation is divided into core clinical and operational modules:

### 1. 📊 Dashboard (`/`)
* **Stock Status Counters**: Live overview of SKUs categorized into:
  * **Adequate Stock**: Operating above Reorder Point (ROP).
  * **At Reorder Point (ROP)**: Stock has dropped to or below the safety threshold.
  * **Below Minimum Level**: Safety stock is compromised.
  * **Out of Stock**: Stock level is 0.
* **FR4 ROP Alert Engine**: Displays drug items needing attention with an instant **"+ Draft PO"** button.
* **FR6 ABC Classification Summary**: Overview of inventory distribution across Category A (Top 75% value), Category B (15%), and Category C (10%).
* **FR7 Expiry Warning Module**: Displays batches expiring within 30 days or already expired, with a one-click **"Quarantine"** button.
* **FR2 Cryptographic Audit Trail Feed**: Real-time table of recent user actions signed with SHA-256 hash chains.

---

### 2. 💊 Stock Catalog (EOQ/ROP) (`/medications/`)
* **Drug Catalog**: Search and filter medications by SKU, drug name, or pharmacy section.
* **Unit of Measure (UOM)**: Built-in dropdown selection supporting 18 standard pharmaceutical formulations (Tablets, Capsules, Vials, Ampoules, Bottles, Blisters, Syringes, Sachets, Boxes, Tubes, Packs, Drops, Inhalers, Suppositories, Ointments, Suspension, Solution, IV Bags).
* **Currency**: All monetary values, unit costs, and ordering parameters are styled in Nigerian Naira (`₦`).
* **Core Optimization Formulas**:
  * **Reorder Point (ROP)**:
    $$ROP = (\text{Daily Usage} \times \text{Lead Time Days}) + \text{Safety Stock}$$
  * **Economic Order Quantity (EOQ)**:
    $$EOQ = \sqrt{\frac{2 \times D \times S}{H}}$$
    *(Where $D$ = Annual Demand, $S$ = Ordering Cost per PO, $H$ = Annual Holding Cost per unit)*.

---

### 3. 🏢 Pharmacy Sections (`/sections/`)
* **Department Configuration**: Manage physical pharmacy locations and departments.
* **Pre-seeded Sections**:
  * *Main Central Pharmacy* (`SEC-MAIN`)
  * *Inpatient Ward Dispensary* (`SEC-INP`)
  * *Outpatient Pharmacy* (`SEC-OUTP`)
  * *Accident & Emergency (A&E) Pharmacy* (`SEC-EMERG`)
  * *Pediatric & Neonatal Pharmacy* (`SEC-PED`)
  * *ICU & Critical Care Pharmacy* (`SEC-ICU`)
* **Form**: Register new sections with unique codes and location notes.

---

### 4. 🏭 Suppliers Directory (`/suppliers/`)
* **Manufacturer & Vendor Management**: Maintain contact details for drug suppliers.
* **Pre-seeded Nigerian Manufacturers**:
  1. *Fidson Healthcare Plc*
  2. *May & Baker Nigeria Plc*
  3. *Emzor Pharmaceutical Industries*
  4. *Swiss Pharma Nigeria Limited (Swipha)*
  5. *GlaxoSmithKline Consumer Nigeria*
* **Form**: Register company names, contact persons, emails, phones, and physical addresses.

---

### 5. 📦 Goods Receipt Intake (`/inventory/receive/`)
* **Stock Intake Workflow**: Register incoming medication shipments from suppliers.
* **Batch Details**: Input Batch Number, Initial Quantity, Manufacture Date, and Expiry Date.
* **Validation**: Enforces strict date checks (Expiry Date must be after Manufacture Date).
* **Automated Actions**:
  * Creates a new `MedicationBatch`.
  * Increases total stock in the catalog.
  * Records a cryptographic audit ledger entry (`GOODS_RECEIPT`).
  * Triggers a real-time broadcast notification to all team members.

---

### 6. ⚡ FEFO Auto Dispense (`/inventory/dispense-fefo/`)
* **First-Expired, First-Out (FEFO) Protocol**: Automatically dispenses medications from batches with the **earliest expiration date** first to prevent drug expiration waste.
* **Multi-Batch Deduction**: If the requested quantity exceeds a single batch, the system sequentially depletes the earliest expiring batches.
* **Alert Triggers**: If stock falls to or below ROP or reaches 0, the system automatically fires a real-time ROP Breach or Out-of-Stock alert.

---

### 7. ⚖️ Physical Stock Audit (`/inventory/adjust/`)
* **Stock Reconciliation**: Conduct physical counts and compare them against system records.
* **Variance Calculation**:
  $$\text{Variance} = \text{Physical Count} - \text{System Stock}$$
* **Audit Trail**: Logs the discrepancy reason, before/after values, user ID, and IP address into the immutable ledger.

---

### 8. 📝 Purchase Orders (EOQ) (`/orders/`)
* **Manual & Automated PO Generation**: View, create, and manage purchase orders.
* **Approval Hierarchy**:
  * **Pharmacist**: Can initiate draft POs or trigger automated ROP draft POs.
  * **Inventory Manager / Admin**: Has exclusive authority to click **"Approve PO"**, changing status from `DRAFT` to `APPROVED`.

---

### 9. 📈 ABC Classification Console (`/analytics/abc/`)
* **Pareto Financial Analysis**: Categorizes inventory by **Annual Consumption Value** ($\text{Annual Demand} \times \text{Unit Cost}$):
  * **Category A (Top 75% Value)**: High-value drugs requiring strict daily cycle counts and tight lead times.
  * **Category B (Next 15% Value)**: Moderate-value items with periodic reviews.
  * **Category C (Remaining 10% Value)**: High-volume, low-value items managed with bulk ordering.

---

### 10. ⚠️ FEFO Expiry Alerts (`/inventory/expiries/`)
* **Expiration Monitoring Tiers**:
  * **EXPIRED**: Past expiration date. Includes a **"Quarantine"** button that sets batch quantity to 0, isolates the stock, and logs an audit trail entry.
  * **URGENT ($\le 30$ Days)**: Nearing expiration within 30 days.
  * **WARNING ($\le 90$ Days)**: Nearing expiration within 90 days.

---

### 11. 🛡️ Immutable Audit Ledger (`/audit/ledger/`)
* **Cryptographic Hash Chain**: Uses SHA-256 hashing to guarantee record integrity.
* **Tamper-Evident Signatures**: Each entry calculates:
  $$\text{Hash} = \text{SHA256}(\text{previous\_hash} + \text{timestamp} + \text{user} + \text{action} + \text{entity} + \text{data})$$
* Ensures full regulatory compliance for pharmaceutical inspections.

---

### 12. 📑 Generate Reports & CSV (`/reports/`)
* **On-Demand Exports**: View live reports for Stock Status, ABC Classification, Expiries, and Audit Logs.
* **One-Click Export**: Click **"Export Current Report (CSV)"** to download clean spreadsheet files for offline record-keeping.

---

### 🔔 Real-Time Notification System
* **Header Notification Bell**: Displays a live badge counter (`#notificationBadge`) of unread alerts.
* **Dropdown Preview**: Click the bell to view recent alerts (PO created/approved, stock intake, ROP breaches).
* **Toast Alerts**: Non-intrusive floating toasts pop up in real time whenever an inventory threshold is breached or a PO is processed.

---

## Multi-Pharmacy Tenant Isolation

The application stores pharmacy data in a shared database. Each pharmacy-owned record is linked to a `Pharmacy` through a required `pharmacy_id`; request middleware derives that ID from the authenticated user's database record and places it on the request. The session also carries the pharmacy ID for context, but authorization always uses the database-backed user association.

The tenant migration creates a **Legacy Pharmacy** and assigns existing users, stock, sales, orders, audit records, and notifications to it. Review and update its name, email, and address in Django admin after deployment. Existing global unique keys for supplier names, section names/codes, medication SKUs, PO numbers, audit IDs, and sale references become unique within each pharmacy.

Apply migrations before starting the updated application:

```sh
python manage.py migrate
```

An authorized platform superuser can create pharmacies in Django admin. When creating a staff user there, select the pharmacy that owns the account; the user's pharmacy becomes the source of tenant context at sign-in. Tenant administrators created through the application can only provision staff within their own pharmacy. Inventory seed data must target a pharmacy explicitly once there is more than one:

```sh
python manage.py seed_stock --pharmacy-id <id>
```

Tenant-aware default ORM managers scope reads, updates, and deletes to the active pharmacy and assign that pharmacy to new records. Related records are checked for matching pharmacy ownership. `all_objects` is an unscoped manager intended only for controlled cross-tenant operations such as global email uniqueness checks; do not use it in request handlers.

There are no separate customer/patient or prescription tables in this codebase. Patient information is stored on `SalesTransaction`, so it is isolated with the sale.

## Hybrid Offline Sync and Native Delivery Blueprint

The hybrid design keeps Django/PostgreSQL as the authority for identity, tenant ownership, permissions, inventory, and immutable audit records. Offline storage is a device-side cache and pending-command queue, not a second authority for dispensing policy. Web access remains optional; installed desktop and Android clients must not depend on opening a public browser.

### Phase 1: Branch-scoped bootstrap

`GET /api/sync/pull/` requires an authenticated user and only returns data for that user's active pharmacy context. A requested `pharmacy_id` is treated as a consistency check, never as authorization. The response includes medication, medication batches, pharmacy sections, branch receipt settings, and an 18-hour HMAC-signed capability token. The token is signed with Django's `SECRET_KEY`, contains user/branch/role/capability claims and an expiry, and is returned with `Cache-Control: no-store`. Clients must treat it as a bearer credential and keep it in platform-secure storage; no signing secret is shipped to a client.

The client storage contract should be implemented behind one `StorageAdapter` interface:

* Windows and Android adapters use SQLite with every business row and query partitioned by `pharmacy_id`; tenant identity is bound to the authenticated account and cannot be changed by an offline command.
* The browser adapter uses IndexedDB with pharmacy-qualified keys and validates the active pharmacy on every read and write.
* All adapters use server-issued UUIDs for record identity and expose the same operations for bootstrap data, pending commands, and sync cursors. Switching accounts or branches must not expose another partition.

The server-side pull endpoint and capability-token issuance are implemented. The browser implementation is in `app/static/js/storage_adapter.js` and `app/static/js/offline_vault.js`, loaded for authenticated pages from `base.html`. Django serves these app assets through its app-directory static finder (the configured `STATICFILES_DIRS` points to the separate `src/static` directory).

The push and pull APIs accept either the authenticated Django session used by the browser or a `Bearer` capability token issued by the pull endpoint. Native/Python sync clients send `SYNC_CAPABILITY_TOKEN` from the process environment as the bearer token; tokens expire after 18 hours and are checked against the current active user, role, and pharmacy. Missing or invalid API authentication returns JSON `401` responses rather than an HTML login redirect.

`StorageAdapter` selects pharmacy-partitioned IndexedDB by default or `NativeSQLiteBridgeAdapter` when `window.PharmaAuditNativeBridge` is injected. The native bridge must implement `getActivePharmacyId`, `setActivePharmacyId`, `getSnapshot`, `putSnapshot`, `clearTenant`, `getPendingSalesCount`, and `commitOfflineSale`; each operation receives the tenant ID and must enforce that partition in SQLite. Switching the active branch clears the prior branch partition; logout clears the active partition. `OfflineVault` returns empty collections/settings when the branch is missing or mismatched, or when the cached capability has expired, and stores only the signed token plus its scoped capability payload. The payload is useful to gate offline UI, but the client cannot validate Django's HMAC without exposing the server secret; the server must validate the signed token and current permissions before accepting writes.

The authenticated layout offers manual `Sync Now`, automatic push/pull retry with exponential backoff, and a 15-second `/healthz/` heartbeat. The service worker keeps health, push, and pull requests network-only so it cannot replay cached branch data. Windows and Android inject native SQLite bridges for snapshots and outbox persistence; both shells also expose native receipt printing.

### Phase 2: Offline dispensing

Queue POS commands locally with UUIDv4 idempotency keys and render receipts from the committed local result. Offline validation must apply FEFO order and reject expired batches; a client-side check improves usability but does not replace server validation. Record each queued event in an append-only SHA-256 hash chain, including controlled-register activity. Do not edit or delete `StockAuditLedger` entries to reconcile an offline device.

### Phase 3: Push, health, and reconciliation

Push accepted commands through an authenticated sync endpoint inside `transaction.atomic()`. Verify capability-token signature, expiry, user, pharmacy, and required permission server-side; re-check current RBAC and batch availability before dispensing. Preserve `IdempotencyMiddleware`/transactional idempotency so a retry can acknowledge the original sale without charging or dispensing twice. Health heartbeats drive bounded exponential-backoff retries and the Online/Offline/Pending-Sync badge. Stock conflicts are reconciled on the server and escalated to authorized administrators; clients never resolve negative stock by silently overwriting server quantities.

### Phase 4: Security and behavior tests

Automated sync tests should cover duplicate retries, tampered hash-chain entries, expired-batch rejection, capability expiry/permission changes, and requests attempting to read or write another pharmacy. Test audit append-only behavior and controlled-register visibility independently of client UI.

### Phases 5 and 6: Installable clients

The Windows deliverable is a PyWebView native shell around the shared Django client, packaged as `PharmaAuditOS_Setup.exe` with per-user SQLite under `%LOCALAPPDATA%\PharmaAuditOS`, Desktop/Start Menu shortcuts, a background sync worker, and native receipt printing.

The Android deliverable is a Chaquopy/Python standalone WebView shell with native SQLite, background/on-resume sync, Android PrintManager fallback, and Bluetooth ESC/POS printing, built as `PharmaAuditOS.apk`. Signing keys belong in the release build environment, not the repository. The web client remains an optional PWA using pharmacy-partitioned IndexedDB. All three clients share the sync contract and retain the same server-side tenant, RBAC, FEFO, idempotency, and audit enforcement.
