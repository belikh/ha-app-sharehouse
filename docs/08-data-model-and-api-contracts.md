# 08 — Canonical Data Model, API Contracts, HA Events & Ingress SPA Architecture

> **Features Covered**: **F24** (Canonical SQLite DDL & Data Model Specification), **F25** (OpenAPI 3.1 REST, Webhook, MQTT & HA Event Contracts)  
> **Machine-Readable Artifacts**: [`specs/schema.sql`](../specs/schema.sql) · [`specs/openapi.yaml`](../specs/openapi.yaml) · [`specs/bill-extraction.schema.json`](../specs/bill-extraction.schema.json) · [`specs/bank-transaction-event.schema.json`](../specs/bank-transaction-event.schema.json) · [`specs/config.yaml`](../specs/config.yaml)  
> **Upstream Dependencies**: [`docs/02-user-personas-ux-and-governance.md`](./02-user-personas-ux-and-governance.md) · [`docs/03-ha-addon-platform-architecture.md`](./03-ha-addon-platform-architecture.md) · [`docs/04-security-privacy-and-auth.md`](./04-security-privacy-and-auth.md) · [`docs/05-email-ingestion-and-bill-parsing.md`](./05-email-ingestion-and-bill-parsing.md) · [`docs/06-financial-ledger-and-splitting-engine.md`](./06-financial-ledger-and-splitting-engine.md) · [`docs/07-australian-banking-and-reconciliation.md`](./07-australian-banking-and-reconciliation.md)

---

## 1. Executive Contract Overview

This document serves as the authoritative implementation guide accompanying ShareHouse's two canonical machine-readable interface specifications:

1. **[`specs/schema.sql`](../specs/schema.sql)** — Executable SQLite 3 WAL DDL defining **58 relational tables** across 6 domains, **28 seeded Chart of Accounts rows** (`1010`–`5190`), and **29 enforcement triggers** (**2 fail-closed `residents` guest default-expiry triggers** + **3 `bank_transactions`/`bank_accounts` `MIXED_PERSONAL` quarantine triggers** + **2 `reconciliation_links` reversal/delete re-quarantine triggers** + **2 `bank_transaction_splits` authoritative-parent & conservation triggers** + **3 `bills` post-approval immutability & anti-replace triggers** + **3 `poll_votes`/`polls` ballot-type & lock triggers** + **11 double-entry ledger balance, immutability & anti-replace triggers** + **3 immutable append-only audit log & anti-replace triggers**) for `/data/sharehouse.db`.
2. **[`specs/openapi.yaml`](../specs/openapi.yaml)** — OpenAPI **3.1.0** (`jsonSchemaDialect: "https://json-schema.org/draft/2020-12/schema"`) specification covering all **3 network listeners** (`:8099` HA Ingress, `:8098` External Portal & Webhooks, Phase 2 `:8097` HACS Companion Integration), **8 security schemes** (including per-provider webhook HMAC schemes), **147 paths**, **176 component schemas**, and all API domains with verbatim parity against [`specs/bill-extraction.schema.json`](../specs/bill-extraction.schema.json) and [`specs/bank-transaction-event.schema.json`](../specs/bank-transaction-event.schema.json).

All runtime contracts adhere strictly to [`specs/config.yaml`](../specs/config.yaml) (`arch: [aarch64, amd64]`, `backup: cold`, `timeout: 30`, `panel_admin: false`, `ingress_stream: true`) and ShareHouse's four canonical persistent storage paths (`/data/sharehouse.db`, `/data/vault.db`, `/data/attachments/`, `/share/sharehouse/bank_imports/`). In addition, this specification locks down the non-REST runtime contracts required for Home Assistant native integration: **MQTT Discovery** (`services: ["mqtt:want"]`), all **10 custom Home Assistant `sharehouse_*` events**, **Companion App Actionable Notifications** (`SH_<DOMAIN>_<ENTITY_ID>_<ACTION>`), the isolated AES-256-GCM **`/data/vault.db`** schema, and the **React 19 + TypeScript + Vite (`base: './'`) Ingress SPA** architecture.

---

## 2. Canonical SQLite Data Model (`/data/sharehouse.db`)

### 2.1 SQLite WAL Runtime Pragmas, Persistent Storage Layout & HA 2026 Runtime Invariants

Every SQLite connection opened by ShareHouse executes the **seven mandatory per-connection pragmas** declared at the head of [`specs/schema.sql`](../specs/schema.sql) (verified on SQLite `3.45.1`):

```sql
PRAGMA foreign_keys = ON;
PRAGMA recursive_triggers = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA wal_autocheckpoint = 1000;
PRAGMA temp_store = MEMORY;
```

- **Mandatory `PRAGMA recursive_triggers = ON` & Anti-Replace Defense-in-Depth**: In SQLite 3, `PRAGMA recursive_triggers` defaults to `OFF`, which allows `INSERT OR REPLACE` / `REPLACE INTO` conflict resolution to silently delete conflicting rows without firing `BEFORE DELETE` triggers. ShareHouse therefore mandates `PRAGMA recursive_triggers = ON;` on every connection **and** pairs it with 4 `BEFORE INSERT` anti-replace triggers (`trg_bills_no_replace`, `trg_journal_entries_no_replace`, `trg_ledger_lines_no_replace`, `trg_audit_events_no_replace`) so posted bills and immutable financial/audit rows cannot be replaced even if an external SQLite client omits `recursive_triggers = ON`.
- **Canonical Persistent Storage Layout (Contract #1)**:
  - **`/data/sharehouse.db`** — Primary SQLite 3 WAL relational database (ledger, bills, banking events, household operations, append-only audit log).
  - **`/data/vault.db`** — Strictly separate AES-256-GCM encrypted secret vault (`chmod 0600`; see §2.6).
  - **`/data/attachments/`** — Raw ingested bill PDFs, EMLs, and receipts referenced by `bill_attachments.storage_rel_path` (governed by `house_settings.raw_artifact_retention`: `0d` / `90d` / `1y` / `7y`).
  - **`/share/sharehouse/bank_imports/`** — Host-mapped watch folder for zero-cost OFX/QFX/CSV/PDF Australian bank statement imports.
- **Canonical HA 2026 Manifest Flags ([`specs/config.yaml`](../specs/config.yaml))**: Multi-arch `arch: [aarch64, amd64]` (zero 32-bit architectures), `backup: cold` with `timeout: 30` (graceful `SIGTERM` → `PRAGMA wal_checkpoint(TRUNCATE)` preventing WAL backup corruption in v1.0, with optional `backup: hot` + `VACUUM INTO` in v1.1), `panel_admin: false` (enabling non-admin HA housemate Ingress access), and `ingress_stream: true` (streaming PDF and bank-statement uploads without Supervisor buffering limits).
- **Zero Floating-Point Currency**: Every monetary column ends in `*_cents` and uses SQLite 64-bit signed `INTEGER`. No `REAL`, `FLOAT`, `NUMERIC`, or `DECIMAL` column is used for currency anywhere in `/data/sharehouse.db`. (`REAL` appears exclusively on non-currency scores/measurements: `confidence_score`, `match_confidence`, `auto_approve_threshold`, `usage_quantity`, and `bill_line_items.quantity`.)
- **Integer Weights, Basis Points & Micro-Units**: Room weights use integer milli-weights (`weight_milli`, e.g., `1300`, `1000`, `850`), tax/percentage/quorum fields use integer basis points (`0..10000` where `10000 = 100.00%`), and Hamilton tie-breaker counters use integer `cent_debt_micro_units` (`1,000,000` micro-units = `1` cent).
- **Zero Cascade Deletion Into Immutable History**: Because `journal_entries`, `ledger_lines`, and `audit_events` enforce unconditional `BEFORE DELETE` and `BEFORE INSERT` anti-replace aborts, every foreign key pointing to or from financial/tenancy history uses `ON DELETE RESTRICT` so historical records can never be silently dropped.
- **Zero Internet-Banking Credential Storage**: Consistent with the hard screen-scraping prohibition under **ASIC ePayments Code Clause 12.2** ([`docs/07`](./07-australian-banking-and-reconciliation.md)), zero bank login password, PIN, or security-question columns exist anywhere in `/data/sharehouse.db` or `/data/vault.db`.

### 2.2 Entity-Relationship Architecture

#### Core Financial, Ingestion & Australian Banking Domain

```mermaid
erDiagram
    HOUSE_SETTINGS ||--o{ ROOMS : "configures"
    HOUSE_SETTINGS ||--o{ RESIDENTS : "contains"
    ROOMS ||--o{ OCCUPANCIES : "assigned_to"
    RESIDENTS ||--o{ OCCUPANCIES : "occupies"
    RESIDENTS ||--|| RESIDENT_PRIVACY_SETTINGS : "controls_self_opt_in"
    RESIDENTS ||--o{ RESIDENT_CENT_DEBTS : "tracks_rounding"

    EMAIL_ACCOUNTS ||--o{ IMAP_WATERMARKS : "tracks_uidvalidity"
    EMAIL_ACCOUNTS ||--o{ INGESTED_EMAILS : "fetches"
    INGESTED_EMAILS ||--o{ BILL_ATTACHMENTS : "extracts"
    VENDOR_PROFILES ||--o{ BILLS : "classifies"
    INGESTED_EMAILS ||--o{ BILLS : "produces"
    BILLS ||--o{ BILL_LINE_ITEMS : "itemizes"
    BILLS ||--o{ BILL_SPLITS : "allocates"
    BILLS ||--o{ BILL_DISPUTES : "flags"

    RESIDENTS ||--o{ BANK_CONNECTIONS : "owns_quarantine"
    BANK_CONNECTIONS ||--o{ BANK_ACCOUNTS : "exposes"
    BANK_ACCOUNTS ||--o{ BANK_TRANSACTIONS : "records_events"
    BANK_CONNECTIONS ||--o{ WEBHOOK_DELIVERIES : "deduplicates"

    JOURNAL_ENTRIES ||--o{ LEDGER_LINES : "must_balance"
    ACCOUNTS ||--o{ LEDGER_LINES : "classifies_coa"
    BILLS ||--o{ JOURNAL_ENTRIES : "posts_ledger"
    BANK_TRANSACTIONS ||--o{ RECONCILIATION_LINKS : "matches"
    JOURNAL_ENTRIES ||--o{ RECONCILIATION_LINKS : "seals"
    OCCUPANCIES ||--o{ MOVE_OUT_SETTLEMENTS : "settles"
```

#### Household Operations, Governance & Immutable Audit Domain

```mermaid
erDiagram
    RESIDENTS ||--o{ EXTERNAL_SESSIONS : "authenticates_8098"
    RESIDENTS ||--o{ WEBAUTHN_CREDENTIALS : "registers_passkey"
    RESIDENTS ||--o{ RESIDENT_INVITES : "claims"

    CHORES ||--o{ CHORE_ASSIGNMENTS : "schedules"
    CHORE_ASSIGNMENTS ||--o{ CHORE_SWAPS : "swaps_turn"
    CONSUMABLES ||--o{ CONSUMABLE_PURCHASES : "records_bought_it"
    POLLS ||--o{ POLL_PARTICIPATIONS : "prevents_double_vote"
    POLLS ||--o{ POLL_VOTES : "stores_detached_ballots"
    HOUSE_RULES ||--o{ HOUSE_RULE_ACKNOWLEDGEMENTS : "tracks_ack"
    RESIDENTS ||--o{ MAINTENANCE_TICKETS : "reports_repairs"
    RESIDENTS ||--o{ ANNOUNCEMENTS : "posts_noticeboard"
    RESIDENTS ||--o{ HOUSE_CALENDAR_EVENTS : "creates_events"
    RESIDENTS ||--o{ PENDING_ACTION_QUEUE : "mirrors_ios_push"
    RESIDENTS ||--o{ AUDIT_EVENTS : "attributed_actor"
```

### 2.3 Six-Domain Table Inventory (58 Tables in Topological Order)

Tables in [`specs/schema.sql`](../specs/schema.sql) are ordered topologically so fresh execution under `PRAGMA foreign_keys = ON` succeeds with zero forward-reference errors:

| Domain | Tables (`58` Total) | Key Invariants Enforced at DB Layer |
|---|---|---|
| **1. Household, Tenancy, Privacy & Auth** (`9`) | `house_settings`, `rooms`, `residents`, `resident_privacy_settings`, `resident_power_meters`, `occupancies`, `resident_invites`, `external_sessions`, `webauthn_credentials` | `residents.role IN ('admin','member','guest','former_tenant')`; case-insensitive `UNIQUE` index `idx_residents_email` on `lower(email)`; `guest` role enforced time-bounded via fail-closed `+14 days` default-expiry triggers (`trg_residents_guest_default_expiry_insert` / `trg_residents_guest_default_expiry_update`) whenever `expires_at` is omitted; `house_settings.vacancy_policy IN ('absorb_by_active','charge_house_fund','charge_landlord')`; `house_settings.settlement_mode IN ('house_pool','peer_to_peer')`; `presence_away_opt_in` & `submeter_attribution_opt_in` default `0`; coarse `presence_status IN ('HOME','AWAY')` with zero GPS columns; `resident_power_meters` enforces `meter_kind IN ('energy_kwh','power_w')`, `attribution_pct_bps BETWEEN 1 AND 10000`, `UNIQUE(house_id, resident_id, ha_entity_id)`, and leading indexes on `house_id` and `resident_id`; SHA-256 hashed tokens (`64` hex). |
| **2. Email Ingestion, Vendors & Attachments** (`5`) | `email_accounts`, `imap_watermarks`, `vendor_profiles`, `ingested_emails`, `bill_attachments` | `UNIQUE(email_account_id, mailbox)` `(UIDVALIDITY, UID)` + `graph_delta_link`; `UNIQUE(email_account_id, message_dedup_hash)` non-PK email dedup; `auto_approve_enabled DEFAULT 0`; `bill_attachments.storage_rel_path` (under `/data/attachments/`) & `retention_expires_at` supporting `0d`/`90d`/`1y`/`7y` purge (uploaded via `/api/v1/bills/upload` or generic `POST /api/v1/attachments`). |
| **3A. CoA, Schedules, Bills, Line Items, Splits, Disputes, Comments & Cent Debt** (`9`) | `accounts` (28 seeded rows), `recurring_schedules`, `bills`, `bill_line_items`, `bill_line_item_allocations`, `bill_splits`, `bill_disputes`, `bill_comments`, `resident_cent_debts` | Exact `specs/bill-extraction.schema.json` enums & payment-ref co-dependencies; `bills.status` includes `REJECTED`; `tax_cents >= 0` (permits `0` for GST-free AU water/council); `GENERATED ALWAYS AS (new_charges_cents + adjustments_credits_cents - personal_excluded_cents) STORED` `splittable_principal_cents`; integer-rational FX columns (`fx_numerator`, `fx_denominator`, `fx_rate_micros`); approval-scoped `validation_status != 'FAIL'`, accounting & chronology `CHECK` allowing broken/rejected HITL drafts while blocking failed/unbalanced approved bills; **3 post-approval immutability & anti-replace triggers** (`trg_bills_immutable_update`, `trg_bills_no_replace`, `trg_bills_immutable_delete`). |
| **4. Australian Banking, Unified Bus, Rules & Split Promotion** (`6`) | `bank_connections`, `bank_accounts`, `bank_transactions`, `webhook_deliveries`, `bank_transaction_rules`, `bank_transaction_splits` | `bank_connections.source_adapter` & `bank_transactions.source_adapter` enforce all 11 approved adapters (zero screen-scraping; file imports watched under `/share/sharehouse/bank_imports/`); `bank_accounts.account_mode DEFAULT 'MIXED_PERSONAL'` + generated `is_mixed_account` + per-account `csv_bank_preset`; `bank_transactions.status IN ('HELD','PENDING_TENTATIVE','SETTLED','DELETED')`; `visibility_scope TEXT NOT NULL DEFAULT 'PRIVATE_QUARANTINE'`; `dedup_hash TEXT NOT NULL UNIQUE`; all 8 strict schema invariants (`I1`–`I8`) enforced as SQLite `CHECK` constraints plus **3 mixed-account DB triggers** (`trg_bank_transactions_mixed_dkim_quarantine_insert` / `_update` watching `reconciliation_status`, and `trg_bank_accounts_downgrade_mixed_quarantine` re-quarantining rows on `DEDICATED_HOUSE` → `MIXED_PERSONAL` downgrade) and **2 `bank_transaction_splits` triggers** enforcing authoritative parent & `SUM(amount_cents) <= parent.amount_cents`; `bank_transaction_rules` (`match_regex` capped at `256` chars + linear-time check); CDR Rule 4.14 `cdr_consent_expires_at` tracking. |
| **3B. Immutable Ledger, Claims & Settlements** (`5`) | `journal_entries`, `ledger_lines`, `reconciliation_links`, `payment_claims`, `move_out_settlements` | All 14 `entry_type` values + `CHECK (entry_type != 'BILL_REVERSAL' OR reverses_entry_id IS NOT NULL)`; single-sided positive `ledger_lines`; `uq_journal_entries_reverses_entry_id` max-1 reversal guard; all **11 ledger triggers**; **2 `reconciliation_links` triggers** re-quarantining `MIXED_PERSONAL` `verified_dkim_email` rows if `CONFIRMED` links are reversed/deleted; `payment_claims` workflow (`PENDING_CONFIRMATION`/`CONFIRMED`/`REJECTED`, exposed via `GET /api/v1/payments`, `/confirm`, `/reject`); `move_out_settlements` AU statutory bond guardrail `CHECK (bond_custodian != 'statutory_authority' OR cash_bond_refund_cents = 0)`. |
| **5. Household Ops, Assets, Meals, Checklists, Idempotency & Governance** (`23`) | `chores`, `chore_assignments`, `chore_swaps`, `chore_acknowledgements`, `consumables`, `consumable_purchases`, `maintenance_tickets`, `house_rules`, `house_rule_acknowledgements`, `announcements`, `polls`, `poll_participations`, `poll_votes`, `house_calendar_events`, `calendar_subscriptions`, `meal_plans`, `household_assets`, `asset_service_logs`, `condition_reports`, `inspection_checklists`, `inspection_checklist_items`, `pending_action_queue`, `client_idempotency_keys` | Detached `poll_participations` vs `poll_votes` enforced by **3 ballot-type triggers** (`trg_poll_votes_ballot_type_insert` / `_update` + `trg_polls_ballot_type_lock`); non-punitive 8-state chore lifecycle + `chore_acknowledgements`; tokenized read-only outbound `.ics` `calendar_subscriptions` + inbound HA `local_calendar` polling; opt-in `meal_plans`; `household_assets` & `asset_service_logs` (`GET /api/v1/assets/{asset_id}` & `/service-logs`) & `condition_reports`; `pending_action_queue` `UNIQUE(resident_id, domain, entity_id, entity_version)`; `client_idempotency_keys` `UNIQUE(resident_id, endpoint, idempotency_key)` backing offline PWA `Idempotency-Key` outbox replay. |
| **6. Immutable Audit Log** (`1`) | `audit_events` | Verbatim [`docs/04` §5.1](./04-security-privacy-and-auth.md) schema (`prev_hash`, `event_hash`, 6-value `auth_channel`) + `trg_audit_events_no_update`, `trg_audit_events_no_delete`, and `trg_audit_events_no_replace` (**3 triggers**). |

#### Canonical Schema Enum Reference (Contracts #2 & #3 Verbatim Parity)

Every enum below matches [`specs/bank-transaction-event.schema.json`](../specs/bank-transaction-event.schema.json), [`specs/bill-extraction.schema.json`](../specs/bill-extraction.schema.json), [`specs/schema.sql`](../specs/schema.sql), and [`specs/openapi.yaml`](../specs/openapi.yaml) verbatim:

| Contract & Field | Count | Canonical Enum Values |
|---|---|---|
| **Contract #3 — `bank_transactions.status`** | `4` | `HELD`, `PENDING_TENTATIVE`, `SETTLED`, `DELETED` *(Up Bank `HELD` authorizations transition idempotently to `SETTLED` or `DELETED` keyed on `external_tx_id` without double-posting)* |
| **Contract #3 — `source_adapter`** | `11` | `up_api`, `banksync`, `redbark`, `pocketsmith`, `simplefin`, `ofx_import`, `csv_import`, `pdf_import`, `email_alert`, `android_notification`, `ios_shortcut` |
| **Contract #3 — `trust_level`** | `5` | `authoritative_api`, `authoritative_file`, `verified_dkim_email`, `tentative_push`, `unverified_quarantine` |
| **Contract #3 — `payment_rail`** | `8` | `npp_osko`, `payid`, `bpay`, `becs_direct_debit`, `payto`, `card`, `internal`, `unknown` |
| **Contract #2 — `ExtractedBill.category`** | `10` | `electricity`, `gas`, `water`, `internet`, `rent`, `council_rates`, `insurance`, `streaming`, `consumables`, `other` |
| **Contract #2 — `ExtractedBill.extraction_tier`** | `5` | `template`, `qr_deterministic`, `local_llm`, `cloud_llm`, `manual` |
| **Contract #2 — `ExtractedBill.payment_method`** | `4` | `manual`, `autopay`, `direct_debit`, `payto` |
| **Contract #2 — `ExtractedBill.meter_read_type`** | `3` | `actual`, `estimated`, `not_applicable` |
| **Ledger — `house_settings.settlement_mode`** | `2` | `house_pool`, `peer_to_peer` |

### 2.4 Seeded 28-Account Share-House Chart of Accounts (`1010`–`5190`)

[`specs/schema.sql`](../specs/schema.sql) seeds all 28 system accounts verbatim from [`docs/06` §2.1](./06-financial-ledger-and-splitting-engine.md):
- **Assets (`1010`–`1300`, 5 accounts)**: `1010` House Bank Operating, `1020` House Kitty, `1100` Resident Receivables, `1200` Landlord Receivable, `1300` Security Bonds Lodged Externally.
- **Liabilities (`2010`–`2400`, 5 accounts)**: `2010` Vendor Payables, `2020` Landlord Payable — Rent, `2200` Security Bonds Held (Ring-Fenced), `2300` Prepaid Rent & Advance Deposits, `2400` Accrued Unbilled Utilities Holdback.
- **Equity (`3010`–`3900`, 3 accounts)**: `3010` Opening Balance Equity, `3020` House Kitty Retained Reserve, `3900` Settlement & Rounding Clearing.
- **Revenue / Contra-Expense Credits (`4010`, `4900`, 2 accounts)**: `4010` Solar Feed-In & Utility Rebate Credits, `4900` Expense Allocation Recovery.
- **Expenses (`5010`–`5190`, 13 accounts)**: `5010` Electricity, `5020` Gas, `5030` Water & Sewerage, `5040` Internet & Telecom, `5050` Rent, `5060` Council Rates & Strata, `5070` Insurance, `5080` Streaming & Subscriptions, `5090` Shared Consumables, `5100` Maintenance & Repairs, `5110` Vacancy Absorption, `5120` Late Fees & Interest, `5190` Other Shared Costs.

### 2.5 All 29 Database-Level Enforcement Triggers

[`specs/schema.sql`](../specs/schema.sql) enforces **29 triggers** (`2` fail-closed `residents` guest default-expiry triggers + `3` `bank_transactions`/`bank_accounts` `MIXED_PERSONAL` quarantine triggers + `2` `reconciliation_links` reversal/delete re-quarantine triggers + `2` `bank_transaction_splits` authoritative-parent & conservation triggers + `3` `bills` post-approval immutability & anti-replace triggers + `3` `poll_votes`/`polls` ballot-type & lock triggers + `8` verbatim from [`docs/06` §2.2](./06-financial-ledger-and-splitting-engine.md) + `1` pre-seal `reverses_entry_id` update guard + `2` verbatim from [`docs/04` §5.1](./04-security-privacy-and-auth.md) + `3` `BEFORE INSERT` anti-replace defense-in-depth guards):

1. **9 Core Double-Entry Ledger Triggers** (all 8 verbatim from [`docs/06` §2.2](./06-financial-ledger-and-splitting-engine.md) plus pre-seal `UPDATE OF reverses_entry_id` defense-in-depth):
   - `trg_journal_entries_must_start_unsealed` (`BEFORE INSERT`, `NEW.is_posted != 0` → `JOURNAL_ENTRY_MUST_START_UNSEALED`)
   - `trg_journal_entries_reverse_only_sealed` (`BEFORE INSERT`, target unsealed → `CANNOT_REVERSE_UNSEALED_ENTRY`)
   - `trg_journal_entries_update_reverse_only_sealed` (`BEFORE UPDATE OF reverses_entry_id`, target unsealed → `CANNOT_REVERSE_UNSEALED_ENTRY`)
   - `trg_journal_entries_seal_balance` (`BEFORE UPDATE OF is_posted`, `OLD=0 -> NEW=1`, verifies `SUM(debit_cents) == SUM(credit_cents)` AND `COUNT(*) >= 2` → `UNBALANCED_JOURNAL_ENTRY`)
   - `trg_journal_entries_immutable_update` (`BEFORE UPDATE`, `OLD.is_posted = 1` → `IMMUTABLE_JOURNAL_ENTRY`)
   - `trg_journal_entries_immutable_delete` (`BEFORE DELETE` → `IMMUTABLE_JOURNAL_ENTRY`)
   - `trg_ledger_lines_no_insert_after_seal` (`BEFORE INSERT`, parent sealed → `IMMUTABLE_JOURNAL_ENTRY`)
   - `trg_ledger_lines_immutable_update` (`BEFORE UPDATE` → `IMMUTABLE_LEDGER_LINE`)
   - `trg_ledger_lines_immutable_delete` (`BEFORE DELETE` → `IMMUTABLE_LEDGER_LINE`)
2. **2 Core Append-Only Audit Log Triggers** (verbatim from [`docs/04` §5.1](./04-security-privacy-and-auth.md)):
   - `trg_audit_events_no_update` (`BEFORE UPDATE ON audit_events` → `'audit_events is immutable: UPDATE forbidden'`)
   - `trg_audit_events_no_delete` (`BEFORE DELETE ON audit_events` → `'audit_events is immutable: DELETE forbidden'`)
3. **4 `BEFORE INSERT` Anti-Replace Defense-in-Depth Triggers** (block `INSERT OR REPLACE` / `REPLACE INTO` even if an external SQLite connection runs with `PRAGMA recursive_triggers = OFF`):
   - `trg_bills_no_replace` (`BEFORE INSERT ON bills` when `id` already exists → `BILL_REPLACE_FORBIDDEN`)
   - `trg_journal_entries_no_replace` (`BEFORE INSERT ON journal_entries` when `id`, `idempotency_key`, `(house_id, entry_number)`, or non-null `reverses_entry_id` already exists → `IMMUTABLE_JOURNAL_ENTRY`)
   - `trg_ledger_lines_no_replace` (`BEFORE INSERT ON ledger_lines` when `id` already exists → `IMMUTABLE_LEDGER_LINE`)
   - `trg_audit_events_no_replace` (`BEFORE INSERT ON audit_events` when `NEW.id IS NOT NULL` and `id` already exists → `'audit_events is immutable: REPLACE forbidden'`)
4. **2 Fail-Closed `residents` Guest Default-Expiry Triggers** (guarantee every `guest` row carries a bounded UTC `expires_at` timestamp even when omitted on insert/update, terminating cleanly under `PRAGMA recursive_triggers = ON`):
   - `trg_residents_guest_default_expiry_insert` (`AFTER INSERT ON residents WHEN NEW.role = 'guest' AND NEW.expires_at IS NULL` → sets `expires_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+14 days')`)
   - `trg_residents_guest_default_expiry_update` (`AFTER UPDATE OF role, expires_at ON residents WHEN NEW.role = 'guest' AND NEW.expires_at IS NULL` → sets `expires_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+14 days')`)
5. **5 `bank_transactions` / `bank_accounts` / `reconciliation_links` Mixed-Account Quarantine Triggers**:
   - `trg_bank_transactions_mixed_dkim_quarantine_insert` (`BEFORE INSERT ON bank_transactions` → `MIXED_PERSONAL_DKIM_QUARANTINE_REQUIRED`)
   - `trg_bank_transactions_mixed_dkim_quarantine_update` (`BEFORE UPDATE OF trust_level, visibility_scope, account_id, reconciliation_status ON bank_transactions` unless backed by a `CONFIRMED` `reconciliation_links` confirmation → `MIXED_PERSONAL_DKIM_QUARANTINE_REQUIRED`)
   - `trg_bank_accounts_downgrade_mixed_quarantine` (`AFTER UPDATE OF account_mode ON bank_accounts` downgrading `DEDICATED_HOUSE` → `MIXED_PERSONAL` resets unconfirmed `verified_dkim_email` rows to `PRIVATE_QUARANTINE`)
   - `trg_reconciliation_links_quarantine_on_update` (`AFTER UPDATE OF match_status, bank_tx_event_id ON reconciliation_links` re-quarantines `MIXED_PERSONAL` `verified_dkim_email` rows to `PRIVATE_QUARANTINE` & `UNMATCHED` if no `CONFIRMED` link remains)
   - `trg_reconciliation_links_quarantine_on_delete` (`AFTER DELETE ON reconciliation_links` re-quarantines `MIXED_PERSONAL` `verified_dkim_email` rows to `PRIVATE_QUARANTINE` & `UNMATCHED` if no `CONFIRMED` link remains)
6. **2 `bank_transaction_splits` Authority & Conservation Triggers**:
   - `trg_bank_tx_splits_enforce_insert` (`BEFORE INSERT ON bank_transaction_splits` requires `parent.trust_level IN ('authoritative_api', 'authoritative_file')` and `SUM(amount_cents) <= parent.amount_cents`)
   - `trg_bank_tx_splits_enforce_update` (`BEFORE UPDATE OF bank_tx_event_id, amount_cents ON bank_transaction_splits` enforces identical authority & conservation invariants)
7. **2 `bills` Post-Approval Update & Delete Immutability Triggers**:
   - `trg_bills_immutable_update` (`BEFORE UPDATE ON bills` locks all financial, currency, FX, vendor, provenance, tax, usage, supersedes, date, payment-ref, and identity columns once `OLD.status NOT IN ('DRAFT', 'NEEDS_REVIEW')`, forbids all backward transitions, and locks terminal states → `IMMUTABLE_POSTED_BILL_EDIT_FORBIDDEN`)
   - `trg_bills_immutable_delete` (`BEFORE DELETE ON bills` when `OLD.status NOT IN ('DRAFT', 'NEEDS_REVIEW')` → `IMMUTABLE_POSTED_BILL_DELETE_FORBIDDEN`)
8. **3 `poll_votes` & `polls` Ballot-Type Enforcement Triggers**:
   - `trg_poll_votes_ballot_type_insert` / `trg_poll_votes_ballot_type_update` (`BEFORE INSERT` / `BEFORE UPDATE OF poll_id, resident_id ON poll_votes` enforce `resident_id IS NULL` on `anonymous_ballot` and `resident_id IS NOT NULL` on `named` polls)
   - `trg_polls_ballot_type_lock` (`BEFORE UPDATE OF ballot_type ON polls` aborts if any `poll_votes` or `poll_participations` exist → `POLL_BALLOT_TYPE_LOCKED_AFTER_VOTE`)

**HMAC-SHA256 Hash-Chain Implementation Note**: Per [`docs/04` §5.1](./04-security-privacy-and-auth.md), the canonical columns on `audit_events` are **`prev_hash`** and **`event_hash`**. Every insert runs inside a serialized `BEGIN IMMEDIATE` transaction with genesis `prev_hash = '0' * 64` and computes:
`event_hash = HMAC-SHA256(audit_signing_key, canonical_json([prev_hash, timestamp_utc, actor_ha_user_id, actor_resident_id, actor_display_name, auth_channel, action, entity_type, entity_id, diff_json]))`
where `audit_signing_key` is a 256-bit secret stored in `/data/vault.db` (`category = 'audit_signing'`). Both `admin` and `member` callers may verify chain integrity via `GET /api/v1/audit/verify`.

### 2.6 Isolated Encrypted Secret Vault (`/data/vault.db`)

Secrets are **never** stored in `/data/sharehouse.db` or plaintext `/data/options.json`. Instead, ShareHouse maintains a strictly separate SQLite WAL database at **`/data/vault.db`** (`chmod 0600`, `sharehouse:sharehouse`), encrypted row-by-row with **AES-256-GCM** (12-byte CSPRNG nonce, 16-byte authentication tag, AAD bound to UTF-8 `sharehouse:vault:v1:{category}:{id}:{key_version}`):

```sql
-- Isolated database: /data/vault.db (NOT part of /data/sharehouse.db / specs/schema.sql)
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE vault_metadata (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    key_mode TEXT NOT NULL DEFAULT 'keyfile' CHECK (key_mode IN ('keyfile', 'passphrase_kek')),
    active_key_version INTEGER NOT NULL DEFAULT 1 CHECK (active_key_version >= 1),
    kdf_algorithm TEXT NOT NULL DEFAULT 'argon2id',
    kdf_salt BLOB CHECK (kdf_salt IS NULL OR length(kdf_salt) = 16),
    kdf_time_cost INTEGER NOT NULL DEFAULT 3,
    kdf_memory_cost_kib INTEGER NOT NULL DEFAULT 65536,
    kdf_parallelism INTEGER NOT NULL DEFAULT 1,
    wrapped_dek_nonce BLOB CHECK (wrapped_dek_nonce IS NULL OR length(wrapped_dek_nonce) = 12),
    wrapped_dek_ciphertext_and_tag BLOB,
    updated_at TEXT NOT NULL
);

CREATE TABLE vault_secrets (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL CHECK (
        category IN (
            'email_imap', 'email_oauth', 'bank_up', 'bank_cdr',
            'webhook_hmac', 'llm_api', 'pdf_password',
            'portal_signing', 'audit_signing', 'core_integration'
        )
    ),
    label TEXT NOT NULL,
    key_version INTEGER NOT NULL DEFAULT 1 CHECK (key_version >= 1),
    nonce BLOB NOT NULL CHECK (length(nonce) = 12),
    ciphertext_and_tag BLOB NOT NULL CHECK (length(ciphertext_and_tag) >= 16),
    masked_hint TEXT NOT NULL,
    expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_vault_secrets_category ON vault_secrets(category);
CREATE INDEX idx_vault_secrets_expires ON vault_secrets(expires_at) WHERE expires_at IS NOT NULL;
```

- **10 Exact Secret Categories**: `email_imap`, `email_oauth`, `bank_up`, `bank_cdr`, `webhook_hmac`, `llm_api`, `pdf_password`, `portal_signing`, `audit_signing`, `core_integration`.
- **Two Key Modes**:
  1. **`keyfile` (Default)**: 256-bit CSPRNG DEK stored at `/data/.master.key` (`0600`) for headless reboots after HAOS updates.
  2. **`passphrase_kek` (Opt-in High-Security)**: Argon2id (`time_cost=3`, `memory_cost=65536` [64 MiB], `parallelism=1`, 16-byte salt) derives a 256-bit KEK wrapping the DEK inside `vault_metadata`; requires `POST /api/v1/vault/unlock` on Ingress (`:8099`) after restart (`423 Locked` until unlocked).

### 2.7 Alembic Migration Conventions & Optional PostgreSQL Parity

- **Pre-Migration Safety Snapshot**: On startup before running `alembic upgrade head`, S6 `init-sharehouse` checks `alembic_version`; if pending revisions exist, it snapshots `/data/sharehouse.db` via `VACUUM INTO '/data/backup/pre_migrate_<rev>.db'` so any interrupted migration rolls back atomically.
- **SQLite Batch Mode (`render_as_batch=True`)**: All Alembic migrations use `with op.batch_alter_table(...)` to safely rebuild tables on SQLite while explicitly re-creating all affected `BEFORE INSERT`/`UPDATE`/`DELETE` triggers (since SQLite drops table triggers during table-recreate swaps) and disabling `PRAGMA foreign_keys` solely inside the atomic migration transaction followed by mandatory `PRAGMA foreign_key_check`.
- **Optional External PostgreSQL DSN**: Power users supplying an external PostgreSQL DSN (`postgresql+psycopg://...`) receive identical 64-bit `BIGINT` (`*_cents`), `TIMESTAMPTZ` UTC timestamps, partial unique indexes, and PL/pgSQL equivalents of all 29 SQLite triggers.

### 2.8 Cross-Document Harmonizations Recorded in M5

| # | Area | Upstream Context | Canonical M5 Resolution |
|---|---|---|---|
| 1 | `audit_events` columns | `docs/02` G5 prose vs `docs/04` §5.1 verbatim DDL | Uses `docs/04` §5.1 verbatim (`timestamp_utc`, `actor_ha_user_id`, `actor_resident_id`, `actor_display_name`, `auth_channel`, `action`, `entity_type`, `entity_id`, `diff_json`, `prev_hash`, `event_hash`); `diff_json` carries `{"before": ..., "after": ...}`. |
| 2 | `resident_cent_debts` | Plural table name in `docs/06` §2.2 | Standardized on plural `resident_cent_debts` keyed by `(house_id, currency, resident_id)` with `cent_debt_micro_units`. |
| 3 | `reconciliation_links` | Named in `docs/06` §7.1 & `docs/07` §5.6 | Standardized on `reconciliation_links` covering both `PROPOSED_HITL` and `CONFIRMED` states. |
| 4 | `external_sessions` | Named in `docs/04` §1.4 | Standardized on `external_sessions` for `:8098` portal sessions. |
| 5 | `account_mode` & `is_mixed_account` | `docs/07` §5.7 uses `account_mode` + boolean phrasing | `bank_accounts` stores `account_mode DEFAULT 'MIXED_PERSONAL'` AND exposes `is_mixed_account` as a `GENERATED ALWAYS AS (...) STORED` column; exposed per account via `BankAccount`, `GET /api/v1/banking/connections/{connection_id}/accounts`, and `PATCH /api/v1/banking/accounts/{account_id}`. |
| 6 | `upgraded_from_event_id` & `superseded_by_event_id` | Bus schema vs `docs/07` §5.4 persistence column | Both columns coexist on `bank_transactions` with self-reference guards; wire payloads omit persistence-only `superseded_by_event_id` per `additionalProperties: false`. |
| 7 | Ledger, audit, mixed-account, split, bill, poll & guest-expiry triggers (`29` total) | 8 triggers in `docs/06` §2.2 + 2 in `docs/04` §5.1 | Preserves all 10 upstream triggers verbatim and adds `trg_journal_entries_update_reverse_only_sealed` + 4 `BEFORE INSERT` anti-replace triggers (`trg_bills_no_replace`, `trg_journal_entries_no_replace`, `trg_ledger_lines_no_replace`, `trg_audit_events_no_replace`) + 2 `residents` guest default-expiry triggers + 5 mixed-account quarantine & `reconciliation_links` re-quarantine triggers + 2 `bank_transaction_splits` triggers + 2 `bills` post-approval immutability triggers + 3 `poll_votes`/`polls` ballot-type & lock triggers. |
| 8 | HITL `FAIL` drafts vs approved bills | `docs/05` §3.5 routes failed math/dates to `NEEDS_REVIEW` | Approval-scoped `CHECK` on `bills` allows `DRAFT`/`NEEDS_REVIEW`/`REJECTED` storage for human repair/dismissal while strictly enforcing `validation_status != 'FAIL'`, the accounting equation, and date chronology on `APPROVED`/`PAID_ZERO`/`PARTIALLY_PAID`/`PAID`. |
| 9 | Webhook route naming & security schemes | `docs/07` §3.5 `/webhooks/up/{connection_id}` vs canonical M5 paths | Canonical OpenAPI paths are `/api/v1/webhooks/up-bank` (`WebhookHmacAuth`, optional `connection_id` query param), `/api/v1/webhooks/banksync` (`BankSyncWebhookAuth`), `/api/v1/webhooks/redbark` (`RedbarkWebhookAuth`), `/api/v1/webhooks/cloudflare-email` (`CloudflareWebhookAuth`), and `/api/v1/banking/mobile-push` (`BearerAuth`). |
| 10 | MQTT Resident Balance ID | `docs/03` §5.3 `_net_balance` vs `docs/06` §10.1 `_balance` | Standardized on `sensor.sharehouse_resident_<id>_net_balance` (`homeassistant/sensor/sharehouse_resident_<id>_net_balance/config`). |
| 11 | `bank_connections.source_adapter` & `settlement_mode` | SQL vs OpenAPI banking/settlement naming | Standardized on `bank_connections.source_adapter` (matching `BankConnection.source_adapter`) and `settlement_mode IN ('house_pool', 'peer_to_peer')` across `specs/schema.sql` and `specs/openapi.yaml` (`HouseSettings`, `HouseSettingsUpdate`, `GET /api/v1/ledger/simplify-debts`, `DebtSimplificationResponse`). |
| 12 | CDR Actionable Push IDs | `docs/02`/`03`/`08`/`09` `SH_CDR_<id>_*` vs `docs/07` §2.5 `SH_BANK_<CONN_ID>_RENEW_CDR` | Standardized on `SH_CDR_<id>_RENEW` / `SH_CDR_<id>_SNOOZE` (matching `SH_<DOMAIN>_<ENTITY_ID>_<ACTION>` grammar in §6.1). |
| 13 | Phase 2 HACS `todo.*` Entity Name | `docs/01`/`02`/`08`/`09` vs `docs/03` §5.5 `todo.sharehouse_shopping` | Standardized on `todo.sharehouse_supplies` for the Phase 2 HACS Companion Integration shared consumables list. |
| 14 | `sharehouse_bill_needs_review` Reason Array | `docs/05` §3.5 `reason_codes` vs `docs/03` §5.2 `reasons[]` | Standardized on `reason_codes` (aligned with `ExtractedBill.anomalies[].code` machine-readable enum identifiers). |
| 15 | `BankAccount.bank_connection_id` | `bank_accounts.bank_connection_id` vs `BankAccount.connection_id` | Standardized on `bank_connection_id` in both `specs/schema.sql` and `specs/openapi.yaml` `BankAccount` schema (while path parameter `{connection_id}` identifies the connection resource). |

---

## 3. Dual-Listener (+ Phase 2 `:8097`) REST & Webhook API Architecture

### 3.1 Three-Listener Security Boundary Topology

```mermaid
flowchart LR
    subgraph HAOS["Home Assistant OS Host"]
        SUP["Supervisor Ingress Proxy (172.30.32.2)"]
        CORE["HA Core (172.30.32.1)"]
    end

    subgraph EXT["External Network (Opt-In TLS Proxy / Tunnel)"]
        PORTAL["Non-HA Housemate / Kiosk / Mobile Push"]
        BANKS["Up Bank / BankSync / Redbark / Cloudflare Webhooks"]
    end

    subgraph APP["ShareHouse App Container (FastAPI, Non-Root)"]
        LA["Listener A :8099 (Ingress Only)"]
        LB["Listener B :8098 (External Portal & Webhooks)"]
        LC["Listener C :8097 (Phase 2 HACS Companion)"]
        SVC["Domain Services + RBAC + Vault + SQLite WAL"]
    end

    SUP -- "172.30.32.2 + X-Remote-User-Id" --> LA
    PORTAL -- "Strips X-Remote-User-* | Cookie / Bearer" --> LB
    BANKS -- "Strips X-Remote-User-* | HMAC-SHA256" --> LB
    CORE -- "172.30.32.1 | CoreIntegrationBearer" --> LC

    LA --> SVC
    LB --> SVC
    LC --> SVC
```

### 3.2 Listener & Security Scheme Enforcement Matrix ([`specs/openapi.yaml`](../specs/openapi.yaml) — 8 Security Schemes)

| Security Scheme | Listener(s) | Wire Mechanism | Fail-Closed Enforcement Rules |
|---|---|---|---|
| **`IngressHeaderAuth`** | `:8099` ONLY | Header `X-Remote-User-Id` | Peer IP MUST equal `172.30.32.2` (else `403 ingress_ip_rejected`). Non-empty immutable HA UUID required on all routes except `GET /api/health` and `GET /api/v1/health`. Never keys on `X-Remote-User-Name`. Unmapped HA users fail closed `403 resident_not_linked`. Admin flags synced via Core WS `config/auth/list` (5-min TTL + immediate invalidation on offboard/role change). |
| **`PortalCookieAuth`** | `:8098` ONLY | Cookie `sh_session` + Header `X-CSRF-Token` | Listener `:8098` is disabled by default (`ports: {"8098/tcp": null}`) and **unconditionally strips** all `X-Remote-User-*` and `X-Ingress-Path` headers. Cookie is `HttpOnly; Secure; SameSite=Lax; Path=/` (7d idle / 30d absolute, SHA-256 hashed in `external_sessions`). All mutating verbs require `X-CSRF-Token` + verified `Origin`/`Referer`. Optional `ha_auth_api` calls `POST http://supervisor/auth` using **`X-Supervisor-Token`** (never `Authorization: Bearer`) + mandatory post-auth `config/auth/list` `is_active` check. |
| **`BearerAuth`** | `:8098` ONLY | `Authorization: Bearer <token>` | Vaulted opaque tokens verified via constant-time `hmac.compare_digest` for (1) Privacy-Locked Kitchen Kiosk (`/api/v1/kiosk/summary`, read-only announcements/consumables, `/consume`, `/scan-barcode`, chore completion — strictly disallowed on `/chores/occurrences/{occurrence_id}/swap` and `/skip`, while financial splits on `/consumables/{item_id}/bought` queue as `PENDING_CONFIRMATION` `202 Accepted` for resident confirmation) and (2) `/api/v1/banking/mobile-push` Android/iOS banking notifications. |
| **`WebhookHmacAuth`** | `:8098` ONLY | Header `X-Up-Authenticity-Signature` | Up Bank API v1 hex HMAC-SHA256 verified over **raw unparsed HTTP body bytes** via `hmac.compare_digest`; invalid signature returns `401 invalid_webhook_signature` + `AuditEvent`. |
| **`BankSyncWebhookAuth`** | `:8098` ONLY | Header `webhook-signature` (+ `webhook-id`, `webhook-timestamp`) | BankSync CDR Standard Webhooks (`v1,<base64>`, `whsec_`-stripped Base64 secret, `±300s` replay window) verified via `hmac.compare_digest`; invalid signature returns `401` + `AuditEvent`. |
| **`RedbarkWebhookAuth`** | `:8098` ONLY | Header `X-Redbark-Signature` | Redbark CDR pass-through HMAC-SHA256 verified over raw body bytes via `hmac.compare_digest`; invalid signature returns `401` + `AuditEvent`. |
| **`CloudflareWebhookAuth`** | `:8098` ONLY | Header `X-ShareHouse-Signature` (+ `X-ShareHouse-Timestamp`) | Cloudflare Email Workers HMAC-SHA256 (`±300s` replay window, `25 MiB` cap) verified via `hmac.compare_digest`; invalid signature returns `401` + `AuditEvent`. |
| **`CoreIntegrationBearer`** | `:8097` ONLY (Phase 2) | `Authorization: Bearer <vault_token>` | Unmapped container-internal `hassio` network listener accepting HA Core (`172.30.32.1`) only; announced via `POST http://supervisor/discovery`; unconditionally strips `X-Remote-User-*` so `:8099` is never weakened. |

### 3.3 Provider-Specific Webhook & Mobile Push Verification Rules (`:8098`)

1. **`POST /api/v1/webhooks/up-bank`** (Up Bank API v1, `WebhookHmacAuth`):
   - Header: `X-Up-Authenticity-Signature` (64-char hex HMAC-SHA256 using vaulted `secretKey` returned once on `POST /webhooks`).
   - Fast-acks `200 OK` within `< 500 ms` and enqueues `PING`, `TRANSACTION_CREATED`, `TRANSACTION_SETTLED`, `TRANSACTION_DELETED` for async fetch & `webhook_deliveries` deduplication.
   - **Idempotent `HELD` → `SETTLED` Lifecycle**: Up Bank `TRANSACTION_CREATED` authorizations enter `bank_transactions` with `status = "HELD"` (`settled_at = null`) and NEVER settle ledger balances; when `TRANSACTION_SETTLED` arrives with the same `external_tx_id`, the row transitions idempotently to `status = "SETTLED"` (updating final settled amount if an authorization changed) without double-posting, or to `status = "DELETED"` if cancelled.
2. **`POST /api/v1/webhooks/banksync`** (BankSync CDR Representative, `BankSyncWebhookAuth`):
   - Standard Webhooks headers: `webhook-id`, `webhook-timestamp` (enforces `abs(now - ts) <= 300s` replay window + 300s `webhook-id` dedup cache), and `webhook-signature` (`v1,<base64>` space-delimited rotation signed with `whsec_`-stripped Base64 secret over `f"{webhook_id}.{webhook_timestamp}.{raw_body}"`).
   - Handles `transactions.delta`, `balances.snapshot`, `sync.completed`, `sync.failed`, `endpoint.test`.
3. **`POST /api/v1/webhooks/redbark`** (Redbark CDR Pass-Through, `RedbarkWebhookAuth`):
   - Header: `X-Redbark-Signature` verified via constant-time HMAC-SHA256 over raw body bytes.
4. **`POST /api/v1/webhooks/cloudflare-email`** (Cloudflare Email Workers, `CloudflareWebhookAuth`):
   - Headers: `X-ShareHouse-Signature` + `X-ShareHouse-Timestamp` (`±300s` replay window).
   - Hard body limit `25 MiB` (`413 Payload Too Large`); duplicate `Message-ID` returns idempotent `200 OK`.
5. **`POST /api/v1/banking/mobile-push`** (Android HA Companion / iOS 27 Shortcuts, `BearerAuth`):
   - Authenticated via `BearerAuth` on `:8098` (or zero-port-forwarding MQTT topic `sharehouse/banking/mobile_push` on LAN).
   - Enforces allowlisted Australian banking app package IDs and emits strictly `trust_level = "tentative_push"`, `status = "PENDING_TENTATIVE"`, `visibility_scope = "PRIVATE_QUARANTINE"` until upgraded within `±3 days` by an authoritative API/file event.

### 3.4 Key RBAC & Privacy Enforcement Rules Across API Domains

- **4 Canonical Roles**: `admin`, `member`, `guest` (enforces `now_utc < expires_at` on every request, returning `403 guest_expired` upon expiry), and `former_tenant` (read-only access to bills/PDFs/ledger lines overlapping `[move_in_date, move_out_date]` + own Move-Out Settlement PDF; auto-deactivates once `net_balance_cents == 0` and 14-day grace expires).
- **Per-Account Mode & Preset Management**: Multi-account connections (e.g., Up Bank exposing personal `Up Everyday` alongside dedicated `Up Essentials Saver`) expose discovered `BankAccount` records via `BankConnection.accounts` and `GET /api/v1/banking/connections/{connection_id}/accounts`; the connection owner configures per-account `account_mode` (`MIXED_PERSONAL` | `DEDICATED_HOUSE`) and `csv_bank_preset` via `PATCH /api/v1/banking/accounts/{account_id}`.
- **Fail-Closed Mixed-Account Quarantine, Split-Debit Isolation & Rules Engine**: `GET /api/v1/banking/transactions` injects `WHERE visibility_scope = 'SHARED_HOUSE'` at the repository layer for every non-owner query and strips `running_balance_cents`, `raw_text`, and `source_metadata` on `MIXED_PERSONAL` accounts. `GET /api/v1/banking/quarantine`, `/promote`, and `/dismiss` return `403` to everyone except the `admin` where `resident_id == bank_connections.connection_owner_id`. `POST /api/v1/banking/quarantine/{event_id}/promote` transitions quarantined `authoritative_api` or `authoritative_file` mixed-account rows to `SHARED_HOUSE`, returning **`409 Conflict`** for `unverified_quarantine`, `tentative_push`, and unconfirmed `MIXED_PERSONAL` `verified_dkim_email` rows (which remain strictly `PRIVATE_QUARANTINE` via DB triggers until upgraded by an authoritative event within `±3 days` or confirmed via `POST /api/v1/banking/reconciliation/match`). When using partial split-debit promotion (`bank_transaction_splits`), the parent `MIXED_PERSONAL` row remains strictly `PRIVATE_QUARANTINE` while `GET /api/v1/banking/transactions/splits` and `GET /api/v1/banking/transactions/{event_id}/splits` expose ONLY `visibility_scope = 'SHARED_HOUSE'` child splits to non-owner housemates (never personal remainder splits or parent totals). Owner bank rules (`/api/v1/banking/rules`, `/dry-run`, and `/apply`) execute automatically on ingest and manually via `/apply`, enforcing linear-time non-backtracking regex validation (`maxLength: 256`).
- **Self-Only Anti-Surveillance Opt-In**: `PATCH /api/v1/privacy/me` modifies only the authenticated caller's own `presence_away_opt_in` and `submeter_attribution_opt_in`. No `admin` endpoint can enable tracking for another housemate.
- **Standard Error Contract (`ErrorResponse`)**: Every `4xx`/`5xx` returns `{"error_code": "...", "message": "...", "details": ..., "request_id": "<uuid>"}`.

---

## 4. Home Assistant MQTT Discovery Specification (Phase 1B)

ShareHouse declares `services: ["mqtt:want"]` in [`specs/config.yaml`](../specs/config.yaml) and resolves broker credentials dynamically via `GET http://supervisor/services/mqtt`. If Mosquitto is not installed, ShareHouse logs a single `INFO` notice and operates seamlessly via Ingress and Core REST/WS. **Transient `POST /core/api/states/*` injection is strictly prohibited** (rejected per [`docs/03` §5.1](./03-ha-addon-platform-architecture.md)) because HA restarts wipe unregistered states and omit Device Registry ownership.

### 4.1 Discovery Topics, LWT Availability, HA Birth & Ghost Cleanup

- **Discovery Config Topic Pattern**: `homeassistant/<component>/sharehouse_<object_id>/config` (`retain=True`, `qos=1`).
- **State & Attribute Topics**: `sharehouse/<scope>/<metric>/state` (`retain=True`) and `sharehouse/<scope>/<metric>/attributes` (`retain=True`).
- **Command & Push Topics**: `sharehouse/cmd/sync_email`, `sharehouse/cmd/sync_bank` (`qos=1`, non-retained), and `sharehouse/banking/mobile_push` (LAN banking push transport authenticated with a vaulted per-device token).
- **Availability / LWT**: LWT configured on connect to topic `sharehouse/status` with payload `"offline"` (`retain=True`, `qos=1`); publishes `"online"` (`retain=True`, `qos=1`) upon connect. Every discovery payload binds `"availability_topic": "sharehouse/status"`.
- **HA Birth Handling**: Subscribes to `homeassistant/status`. Whenever Home Assistant publishes `"online"`, ShareHouse immediately republishes all discovery config payloads, current states/attributes, and `"online"` on `sharehouse/status`.
- **Ghost-Entity Cleanup**: When a resident is offboarded or deactivated, ShareHouse publishes an **empty retained payload** (`""`, `retain=True`, `qos=1`) to each retired `homeassistant/<component>/sharehouse_resident_<id>_*/config` topic so Home Assistant cleanly removes the entity from the Entity Registry.
- **Deterministic Monetary Formatting**: Monetary MQTT state strings are formatted deterministically from integer minor units (`cents // 100` and `abs(cents) % 100` using ISO 4217 exponent — zero floats), while `json_attributes_topic` includes exact integer `*_cents`.
- **Why `calendar` & `todo` Are Not MQTT**: Home Assistant MQTT Discovery does not support `calendar` or `todo` platforms. Phase 1 syncs consumables and house dates into existing user `todo.*` and `calendar.*` entities via Core REST/WS (including the Phase 1 `GET /core/api/calendars/<id>` `uid` fetch + Core WS `calendar/event/delete` workaround for updates/deletions). Phase 2's optional HACS Companion Integration over `:8097` exposes native `calendar.sharehouse_*` and `todo.sharehouse_supplies` entities.

### 4.2 Parent Hub (`sharehouse_hub`) & Child Resident (`sharehouse_resident_<id>`) Entities

| Device | Entity ID | Discovery Topic | Key Attributes / Notes |
|---|---|---|---|
| **Parent (`sharehouse_hub`)** | `sensor.sharehouse_total_unpaid_bills` | `homeassistant/sensor/sharehouse_total_unpaid_bills/config` | `device_class: monetary`, `state_class: total`, `total_unpaid_cents` |
| **Parent (`sharehouse_hub`)** | `sensor.sharehouse_bills_awaiting_review` | `homeassistant/sensor/sharehouse_bills_awaiting_review/config` | `state_class: measurement`, HITL review count |
| **Parent (`sharehouse_hub`)** | `sensor.sharehouse_next_bill_due` | `homeassistant/sensor/sharehouse_next_bill_due/config` | `device_class: timestamp`, `bill_id`, `vendor_name`, `amount_cents` |
| **Parent (`sharehouse_hub`)** | `sensor.sharehouse_house_pool_balance` | `homeassistant/sensor/sharehouse_house_pool_balance/config` | `device_class: monetary` (Virtual House Pool ONLY — never personal balance) |
| **Parent (`sharehouse_hub`)** | `sensor.sharehouse_kitty_balance` | `homeassistant/sensor/sharehouse_kitty_balance/config` | `device_class: monetary`, `kitty_balance_cents` |
| **Parent (`sharehouse_hub`)** | `sensor.sharehouse_unpaid_bills_count` | `homeassistant/sensor/sharehouse_unpaid_bills_count/config` | `state_class: measurement` |
| **Parent (`sharehouse_hub`)** | `sensor.sharehouse_disputed_bills_count` | `homeassistant/sensor/sharehouse_disputed_bills_count/config` | `state_class: measurement` |
| **Parent (`sharehouse_hub`)** | `binary_sensor.sharehouse_arrears_alert` | `homeassistant/binary_sensor/sharehouse_arrears_alert/config` | `device_class: problem` (`ON`/`OFF`) |
| **Parent (`sharehouse_hub`)** | `binary_sensor.sharehouse_kitty_low` | `homeassistant/binary_sensor/sharehouse_kitty_low/config` | `device_class: problem` (`ON`/`OFF`) |
| **Parent (`sharehouse_hub`)** | `binary_sensor.sharehouse_email_sync_healthy` | `homeassistant/binary_sensor/sharehouse_email_sync_healthy/config` | `device_class: connectivity` (`ON`/`OFF`) |
| **Parent (`sharehouse_hub`)** | `binary_sensor.sharehouse_cashflow_shortfall_risk` | `homeassistant/binary_sensor/sharehouse_cashflow_shortfall_risk/config` | `device_class: problem` (`ON` when 30-day `shortfall_cents > 0`), `shortfall_cents`, `lowest_balance_date` |
| **Parent (`sharehouse_hub`)** | `button.sharehouse_sync_emails_now` | `homeassistant/button/sharehouse_sync_emails_now/config` | `command_topic: sharehouse/cmd/sync_email`, `payload_press: PRESS` |
| **Parent (`sharehouse_hub`)** | `button.sharehouse_sync_banks_now` | `homeassistant/button/sharehouse_sync_banks_now/config` | `command_topic: sharehouse/cmd/sync_bank`, `payload_press: PRESS` |
| **Child (`sharehouse_resident_<id>`)** | `sensor.sharehouse_resident_<id>_net_balance` | `homeassistant/sensor/sharehouse_resident_<id>_net_balance/config` | `via_device: sharehouse_hub`, `device_class: monetary`, `net_balance_cents`, `bond_held_cents` |
| **Child (`sharehouse_resident_<id>`)** | `binary_sensor.sharehouse_resident_<id>_has_overdue` | `homeassistant/binary_sensor/sharehouse_resident_<id>_has_overdue/config` | `via_device: sharehouse_hub`, `device_class: problem` |
| **Child (`sharehouse_resident_<id>`)** | `sensor.sharehouse_resident_<id>_next_chore` | `homeassistant/sensor/sharehouse_resident_<id>_next_chore/config` | `via_device: sharehouse_hub`, `chore_id`, `occurrence_id`, `due_at` |

### 4.3 Concrete MQTT Discovery JSON Payloads

#### Parent Hub Monetary Sensor (`homeassistant/sensor/sharehouse_total_unpaid_bills/config`)
```json
{
  "name": "Total Unpaid Bills",
  "unique_id": "sharehouse_total_unpaid_bills",
  "object_id": "sharehouse_total_unpaid_bills",
  "state_topic": "sharehouse/hub/total_unpaid_bills/state",
  "json_attributes_topic": "sharehouse/hub/total_unpaid_bills/attributes",
  "availability_topic": "sharehouse/status",
  "payload_available": "online",
  "payload_not_available": "offline",
  "device_class": "monetary",
  "state_class": "total",
  "unit_of_measurement": "AUD",
  "icon": "mdi:cash-clock",
  "device": {
    "identifiers": ["sharehouse_hub"],
    "name": "ShareHouse Hub",
    "manufacturer": "ShareHouse",
    "model": "ShareHouse Home Assistant App",
    "sw_version": "1.0.0",
    "configuration_url": "homeassistant://hassio/ingress/d49a5b82_sharehouse"
  }
}
```

#### Parent Hub Command Button (`homeassistant/button/sharehouse_sync_emails_now/config`)
```json
{
  "name": "Sync Emails Now",
  "unique_id": "sharehouse_sync_emails_now",
  "object_id": "sharehouse_sync_emails_now",
  "command_topic": "sharehouse/cmd/sync_email",
  "payload_press": "PRESS",
  "availability_topic": "sharehouse/status",
  "payload_available": "online",
  "payload_not_available": "offline",
  "icon": "mdi:email-sync",
  "device": {
    "identifiers": ["sharehouse_hub"]
  }
}
```

#### Child Resident Net Balance Sensor (`homeassistant/sensor/sharehouse_resident_res_alex_01_net_balance/config`)
```json
{
  "name": "Net Balance",
  "unique_id": "sharehouse_resident_res_alex_01_net_balance",
  "object_id": "sharehouse_resident_res_alex_01_net_balance",
  "state_topic": "sharehouse/resident/res_alex_01/net_balance/state",
  "json_attributes_topic": "sharehouse/resident/res_alex_01/net_balance/attributes",
  "availability_topic": "sharehouse/status",
  "payload_available": "online",
  "payload_not_available": "offline",
  "device_class": "monetary",
  "unit_of_measurement": "AUD",
  "icon": "mdi:account-cash",
  "device": {
    "identifiers": ["sharehouse_resident_res_alex_01"],
    "via_device": "sharehouse_hub",
    "name": "ShareHouse — Alex",
    "manufacturer": "ShareHouse",
    "model": "ShareHouse Resident"
  }
}
```

---

## 5. Custom Home Assistant Event Contracts (All 10 `sharehouse_*` Events)

ShareHouse fires custom events onto the Home Assistant Event Bus via `POST http://supervisor/core/api/events/<event_type>` (`Authorization: Bearer ${SUPERVISOR_TOKEN}`). Every monetary field uses 64-bit integer minor units (`*_cents`). **Events are never emitted for `PRIVATE_QUARANTINE` personal banking transactions.**

### 5.1 `sharehouse_bill_received`
```json
{
  "bill_id": "bill_elec_2026_04",
  "vendor_name": "Origin Energy",
  "category": "electricity",
  "new_charges_cents": 25368,
  "total_amount_due_cents": 43368,
  "currency": "AUD",
  "due_date": "2026-04-28",
  "extraction_tier": "template",
  "confidence_score": 0.96,
  "timestamp_utc": "2026-04-15T00:14:22Z"
}
```

### 5.2 `sharehouse_bill_needs_review`
```json
{
  "bill_id": "bill_elec_2026_04",
  "vendor_name": "Origin Energy",
  "validation_status": "WARN",
  "reason_codes": ["ARREARS_CARRIED_OVER"],
  "confidence_score": 0.96,
  "due_date": "2026-04-28",
  "pdf_password_required": false,
  "timestamp_utc": "2026-04-15T00:14:23Z"
}
```

### 5.3 `sharehouse_bill_approved`
```json
{
  "bill_id": "bill_elec_2026_04",
  "vendor_name": "Origin Energy",
  "category": "electricity",
  "splittable_principal_cents": 25368,
  "principal_cents": 25368,
  "currency": "AUD",
  "due_date": "2026-04-28",
  "approved_by_user_id": "ha_uuid_sam_01",
  "auto_approved": false,
  "split_count": 4,
  "timestamp_utc": "2026-04-15T08:30:00Z"
}
```

### 5.4 `sharehouse_bill_due`
```json
{
  "bill_id": "bill_elec_2026_04",
  "vendor_name": "Origin Energy",
  "due_date": "2026-04-28",
  "days_until_due": 3,
  "unpaid_resident_ids": ["res_alex_01"],
  "remaining_cents": 7046,
  "unpaid_amount_cents": 7046,
  "currency": "AUD",
  "status": "PARTIALLY_PAID",
  "timestamp_utc": "2026-04-25T09:00:00Z"
}
```

### 5.5 `sharehouse_payment_matched`
```json
{
  "transaction_event_id": "44444444-4444-4444-8444-444444444401",
  "source_adapter": "email_alert",
  "trust_level": "verified_dkim_email",
  "amount_cents": 11250,
  "currency": "AUD",
  "matched_entity_type": "resident_charge",
  "matched_entity_id": "bill_elec_2026_04",
  "confidence": 0.96,
  "resident_id": "res_bob_02",
  "bill_ids": ["bill_elec_2026_04"],
  "payment_rail": "npp_osko",
  "requires_hitl": false,
  "occurred_at": "2026-04-02T03:20:10Z"
}
```

### 5.6 `sharehouse_payment_confirmed`
```json
{
  "transaction_event_id": "22222222-2222-4222-8222-222222222201",
  "journal_entry_id": "je_20260401_0042",
  "reconciliation_type": "resident_inflow",
  "resident_id": "res_alice_01",
  "bill_id": "bill_rent_2026_04",
  "settled_bill_ids": ["bill_rent_2026_04", "bill_elec_2026_04", "bill_net_2026_04"],
  "settled_charge_ids": ["chg_rent_apr", "chg_elec_apr", "chg_net_apr"],
  "amount_cents": 42300,
  "overpayment_credit_cents": 18,
  "currency": "AUD",
  "confirmed_by_user_id": "system:bank_reconciler",
  "new_balance_cents": -18,
  "payment_rail": "npp_osko",
  "settled_at": "2026-04-01T00:13:02Z"
}
```

### 5.7 `sharehouse_chore_due`
```json
{
  "chore_id": "chore_bins_01",
  "occurrence_id": "occ_20260414_17",
  "chore_name": "Put Recycling & Red Bins Out",
  "assigned_resident_id": "res_alex_01",
  "due_at": "2026-04-14T20:00:00+10:00",
  "effort_points": 1
}
```

### 5.8 `sharehouse_chore_completed`
```json
{
  "chore_id": "chore_bins_01",
  "occurrence_id": "occ_20260414_17",
  "chore_name": "Put Recycling & Red Bins Out",
  "completed_by_resident_id": "res_alex_01",
  "completed_at": "2026-04-14T19:12:04Z",
  "completion_channel": "actionable_notification",
  "next_assigned_resident_id": "res_priya_03"
}
```

### 5.9 `sharehouse_cdr_consent_expiring`
```json
{
  "bank_connection_id": "conn_banksync_cba_01",
  "provider": "banksync",
  "institution_name": "CommBank",
  "account_label": "House Bills Account",
  "expires_at": "2027-04-01T00:00:00Z",
  "days_remaining": 7,
  "reauth_url": "https://banksync.io/australia/open-banking-api",
  "severity": "warning"
}
```

### 5.10 `sharehouse_arrears_detected`
```json
{
  "bill_id": "bill_elec_2026_04",
  "vendor_name": "Origin Energy",
  "currency": "AUD",
  "previous_balance_cents": 18000,
  "payments_received_cents": 0,
  "overdue_carryover_cents": 18000,
  "ledger_unpaid_vendor_cents": 0,
  "discrepancy_cents": 18000,
  "new_charges_cents": 25368,
  "total_amount_due_cents": 43368,
  "prior_bill_marked_paid": true,
  "payment_not_credited_alert": true,
  "severity": "critical"
}
```

---

## 6. Companion App Actionable Notification Contract

### 6.1 Non-Negotiable Platform & Security Invariants

1. **Action ID Grammar**: `SH_<DOMAIN>_<ENTITY_ID>_<ACTION>` (`^SH_[A-Z]+_[A-Za-z0-9]+_[A-Z0-9_]+$`), where `<DOMAIN>` is `BILL`, `PAYMENT`, `CHORE`, `CDR`, or `SETTLE`.
2. **Android 3-Action Hard Limit**: Every notification payload strictly enforces **max 3 actions** (`<= 3` action buttons; `len(data.actions) <= 3`) for Android Companion compatibility, because Android silently truncates actions beyond 3.
3. **Mandatory `event.context.user_id` RBAC Verification**: ShareHouse subscribes to `mobile_app_notification_action` over `ws://supervisor/core/websocket`, resolves `event.context.user_id` against `residents.ha_user_id`, and enforces exact role permissions BEFORE mutating any state:
   - `SH_BILL_<id>_APPROVE`, `SH_BILL_<id>_DISMISS`, `SH_PAYMENT_<id>_CONFIRM`, `SH_PAYMENT_<id>_REJECT`, `SH_CDR_<id>_RENEW`, `SH_CDR_<id>_SNOOZE`: **`admin` ONLY**.
   - `SH_BILL_<id>_MARK_PAID`, `SH_BILL_<id>_DISPUTE`, `SH_SETTLE_<id>_CONFIRM`: assigned active `member` or `admin`.
   - `SH_CHORE_<id>_COMPLETE`, `SH_CHORE_<id>_SWAP`, `SH_CHORE_<id>_SKIP`: assigned resident or active `admin`/`member`.
   - Unauthorized or expired callers are rejected and logged in `audit_events` (`auth_channel = 'actionable_notification'`).
4. **iOS Background-Drop Resilience (`home-assistant/iOS#6266`)**: Because iOS may abort background notification callbacks with `NSURLErrorDomain -999` without retry, every action is idempotent on `(resident_id, domain, entity_id, entity_version)` via `pending_action_queue`, mirrored in the In-App **Pending Confirmations Queue**, and cleared on confirmation via a same-`tag` receipt notification.

### 6.2 Concrete Actionable Notification Payloads

#### A. Resident Bill Share Due (3 Buttons, Including `textInput` Dispute)
```json
{
  "title": "Origin Electricity split — your share: A$70.46",
  "message": "Due 28 Apr · New charges A$253.68 (A$180.00 prior arrears excluded). PayID memo: SH-2026-04-ELEC",
  "data": {
    "tag": "SH_BILL_42",
    "group": "sharehouse_bills",
    "url": "/sharehouse/bills/42",
    "clickAction": "/sharehouse/bills/42",
    "actions": [
      { "action": "SH_BILL_42_MARK_PAID", "title": "Mark Paid", "authenticationRequired": true },
      { "action": "URI", "title": "View PDF", "uri": "/sharehouse/bills/42" },
      {
        "action": "SH_BILL_42_DISPUTE",
        "title": "Dispute",
        "behavior": "textInput",
        "textInputPlaceholder": "Briefly note what looks off..."
      }
    ]
  }
}
```

#### B. Admin HITL Bill Review Ready (3 Buttons)
```json
{
  "title": "Bill ready for review: Origin Energy (A$253.68)",
  "message": "96% template match · Warning: A$180.00 carried-over arrears detected.",
  "data": {
    "tag": "SH_BILL_REVIEW_42",
    "group": "sharehouse_admin",
    "url": "/sharehouse/bills/review/42",
    "clickAction": "/sharehouse/bills/review/42",
    "actions": [
      { "action": "SH_BILL_42_APPROVE", "title": "Approve & Split", "authenticationRequired": true },
      { "action": "URI", "title": "Open Review", "uri": "/sharehouse/bills/review/42" },
      { "action": "SH_BILL_42_DISMISS", "title": "Dismiss", "destructive": true }
    ]
  }
}
```

#### C. Peer Chore Due (3 Buttons, Non-Punitive Copy)
```json
{
  "title": "Bin night tonight — Alex's turn",
  "message": "Yellow Recycling & Red Waste out by 20:00.",
  "data": {
    "tag": "SH_CHORE_19",
    "group": "sharehouse_chores",
    "url": "/sharehouse/chores",
    "clickAction": "/sharehouse/chores",
    "actions": [
      { "action": "SH_CHORE_19_COMPLETE", "title": "Mark Done" },
      { "action": "SH_CHORE_19_SWAP", "title": "Request Swap" },
      { "action": "SH_CHORE_19_SKIP", "title": "Snooze Tomorrow" }
    ]
  }
}
```

#### D. Australian CDR Rule 4.14 12-Month Consent Expiring (3 Buttons, Admin Only)
```json
{
  "title": "BankSync CDR consent expires in 7 days",
  "message": "CommBank (House Bills Account) requires 12-month CDR Rule 4.14 renewal before 01 Apr 2027.",
  "data": {
    "tag": "SH_CDR_3",
    "group": "sharehouse_admin",
    "url": "/sharehouse/settings/banking",
    "clickAction": "/sharehouse/settings/banking",
    "actions": [
      { "action": "URI", "title": "Open Renewal", "uri": "https://banksync.io/australia/open-banking-api" },
      { "action": "SH_CDR_3_RENEW", "title": "Mark Renewed", "authenticationRequired": true },
      { "action": "SH_CDR_3_SNOOZE", "title": "Remind in 3 Days" }
    ]
  }
}
```
*Platform Note*: Direct external URL launch uses `"action": "URI"` (required by Home Assistant Android & iOS Companion App to open `"uri"`), while `"SH_CDR_3_RENEW"` and `"SH_CDR_3_SNOOZE"` are server-side callbacks verified against `event.context.user_id` (`admin` only).

#### E. Same-Tag Receipt Confirmation (Clears Stale Buttons for iOS `#6266`)
```json
{
  "title": "Payment recorded: A$70.46",
  "message": "Origin Electricity share marked paid (confirmed via Companion App).",
  "data": {
    "tag": "SH_BILL_42",
    "group": "sharehouse_bills",
    "actions": []
  }
}
```

---

## 7. Frontend SPA Ingress Architecture (React 19 + TypeScript + Vite)

### 7.1 Zero-Node Static Build & `base: './'`

The frontend uses **React 19 + TypeScript + Tailwind CSS + shadcn/ui**, compiled during the Docker build stage (`node:22-alpine`) with **`base: './'`** in `vite.config.ts`. Static output is copied into read-only `/app/static/` (`0555`/`0444`) and served directly by FastAPI, incurring **0 MB** runtime Node.js RAM on HA Green and Raspberry Pi 4.

### 7.2 Server-Side `X-Ingress-Path` Validation & Context-Specific Escaping (CVE-2025-11360)

On Listener A (`:8099`), FastAPI strictly validates `X-Ingress-Path` using `\A...\Z` with `fullmatch` (preventing trailing-newline bypasses on `$`), then injects it strictly via HTML attribute escaping into `<meta name="ingress-path" content="...">` — **never** into `<base href>` or raw inline JavaScript:

```python
import html
import json
import re
from fastapi import HTTPException

INGRESS_PATH_RE = re.compile(r"\A/api/hassio_ingress/[A-Za-z0-9_-]{8,128}\Z")

def validate_ingress_path(raw_header: str | None) -> str:
    if not raw_header or not INGRESS_PATH_RE.fullmatch(raw_header):
        raise HTTPException(status_code=400, detail="Invalid X-Ingress-Path")
    return raw_header

def render_index_html(template_html: str, ingress_path: str) -> str:
    safe_attr = html.escape(ingress_path, quote=True)
    return template_html.replace("__SH_INGRESS_PATH__", safe_attr, 1)

def safe_json_dumps(payload: dict) -> str:
    return (
        json.dumps(payload, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
```

On Listener B (`:8098`), `X-Ingress-Path` is unconditionally stripped and forced to `""`.

### 7.3 React Router `basename`, Fetch Client & Dynamic PWA Manifest

```tsx
// src/lib/ingress.ts
export function getIngressBasePath(): string {
  const meta = document.querySelector('meta[name="ingress-path"]');
  const value = meta?.getAttribute("content") ?? "";
  return value.startsWith("/api/hassio_ingress/") ? value : "";
}

export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const base = getIngressBasePath();
  const headers = new Headers(init.headers);
  const csrf = window.__SH_CSRF_TOKEN__;
  if (csrf && init.method && !["GET", "HEAD", "OPTIONS"].includes(init.method.toUpperCase())) {
    headers.set("X-CSRF-Token", csrf);
  }
  return fetch(`${base}${path}`, { ...init, headers, credentials: "include" });
}
```

- **Router Mount**: `<BrowserRouter basename={getIngressBasePath() || "/"}>`.
- **Dynamic PWA Manifest & Offline IndexedDB Outbox (`home-assistant/supervisor#6605`)**: `<link rel="manifest" href="./manifest.webmanifest" crossorigin="use-credentials">`. FastAPI renders `/manifest.webmanifest` per request with `start_url: f"{ingress_path}/"`, `scope: f"{ingress_path}/"`, `Service-Worker-Allowed: /`, and `Cache-Control: private, no-store`. The Service Worker caches read shells and queues offline mutations (supply additions, `"Bought It"` drafts, chore completions, manual expense drafts) in an IndexedDB outbox keyed by UUID `Idempotency-Key` header (`client_idempotency_keys` table) for idempotent replay on reconnect.

### 7.4 Home Assistant 2026.8 Iframe Safe-Area Handshake (`handleSafeArea: true`)

To prevent notch and bottom-indicator overlap inside the Home Assistant Mobile Companion App while preserving backward compatibility with HA `2026.2`–`2026.7` and standalone `:8098`:

```ts
// src/lib/haSafeArea.ts
export function initHaSafeAreaSubscription(): () => void {
  const root = document.documentElement;
  root.style.setProperty("--sh-safe-top", "env(safe-area-inset-top, 0px)");
  root.style.setProperty("--sh-safe-right", "env(safe-area-inset-right, 0px)");
  root.style.setProperty("--sh-safe-bottom", "env(safe-area-inset-bottom, 0px)");
  root.style.setProperty("--sh-safe-left", "env(safe-area-inset-left, 0px)");

  if (window.parent === window) {
    return () => {};
  }

  const onMessage = (event: MessageEvent): void => {
    // Mandatory origin/source boundary check (docs/03 §4.3 & docs/04 T-09)
    if (event.source !== window.parent) {
      return;
    }
    const insets = event.data?.safeAreaInsets;
    if (!insets || typeof insets !== "object") {
      return;
    }
    for (const side of ["top", "right", "bottom", "left"] as const) {
      const px = insets[side];
      if (typeof px === "number" && Number.isFinite(px) && px >= 0 && px <= 200) {
        root.style.setProperty(`--sh-safe-${side}`, `${px}px`);
      }
    }
  };

  window.addEventListener("message", onMessage);
  window.parent.postMessage(
    { type: "home-assistant/subscribe-properties", handleSafeArea: true },
    "*"
  );

  return () => window.removeEventListener("message", onMessage);
}
```

### 7.5 Responsive Breakpoints & Privacy-Locked Kiosk Layout

- **`< 768px` (Mobile Ingress / Companion App)**: 5-tab bottom navigation (`Home`, `Bills`, `Chores`, `Supplies`, `House`) padded with `var(--sh-safe-bottom)`.
- **`768px–1199px` (Tablet Ingress)**: Auto-collapsed left icon rail to avoid double-sidebar clutter inside HA Ingress.
- **`>= 1200px` / Standalone `:8098`**: Expanded left navigation rail.
- **`/kiosk` (`>= 1024px` landscape)**: Chrome-free Kitchen Wall-Tablet grid backed exclusively by `GET /api/v1/kiosk/summary`, enforcing `>= 48x48px` touch targets and displaying aggregate bill countdowns only (zero individual balances or personal bank data).

---

## 8. Verified References

- [Home Assistant App Ingress Developer Guide](https://contributors.home-assistant.io/apps/guides/ingress/)
- [Home Assistant App Security Guide](https://contributors.home-assistant.io/security/guides/apps/)
- [Home Assistant Supervisor Services & Auth API](https://contributors.home-assistant.io/apps/supervisor-api/services/)
- [Home Assistant MQTT Discovery Documentation](https://www.home-assistant.io/integrations/mqtt/#mqtt-discovery)
- [Home Assistant Companion App Actionable Notifications](https://companion.home-assistant.io/docs/notifications/actionable-notifications/)
- [Home Assistant iOS Background Notification Drop Issue (#6266)](https://github.com/home-assistant/iOS/issues/6266)
- [Home Assistant Supervisor Ingress Manifest Issue (#6605)](https://github.com/home-assistant/supervisor/issues/6605)
- [SQLite Write-Ahead Logging (WAL) Documentation](https://www.sqlite.org/wal.html)
- [OpenAPI Specification v3.1.0](https://spec.openapis.org/oas/v3.1.0)
- [JSON Schema Draft 2020-12 Specification](https://json-schema.org/draft/2020-12/schema)
- [Up Bank API v1 Developer Documentation](https://developer.up.com.au/)
- [Standard Webhooks Specification](https://www.standardwebhooks.com/)
- [ASIC ePayments Code (Clause 12.2)](https://download.asic.gov.au/media/lloeicwb/epayments-code-published-02-june-2022.pdf)
- [Next Document: 09 — Implementation Roadmap, Risk Register & Verification Plan](./09-implementation-roadmap-and-testing-plan.md)
