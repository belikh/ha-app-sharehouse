# Project: ShareHouse — Home Assistant App (Add-on) for Share House Management

> **Status**: Planning, Canonical Specification & 5-Tier Verification Complete (Milestones M1–M5 Done; M6 Tier 5 Adversarial & Competitive-Superiority Hardening Verified — 137/137 Tests Passing)
> **Original Request**: `/home/antigravity/.agents/teamwork/ORIGINAL_REQUEST.md`
> **Target Deliverable Type**: Comprehensive, verified planning-stage research, system architecture, canonical schemas/manifests, and implementation/verification roadmap in `/home/antigravity`.

---

## Architecture

### System Overview
**ShareHouse** (`slug: sharehouse`) is a local-first, privacy-respecting **Home Assistant App (Add-on)** — noting Home Assistant 2026.2's UI/documentation rename of Add-ons to "Apps" while preserving Supervisor `/addons` mechanics — designed to serve as a unified **Share House Operating System**. It unifies:
1. **Automated Email Ingestion & Bill Parsing** (dedicated house mailbox over IMAP/TLS, Microsoft Graph Device Code Flow, optional Cloudflare Email Workers / BYO-GCP Gmail API, and a 4-stage cascading extraction pipeline with HITL review).
2. **Double-Entry Financial Ledger, Splitting & Debt Settlement** (64-bit integer minor units, carried-over arrears anti-double-counting, occupancy-date proration, Hamilton largest-remainder rounding with rotating cent-debt tie-breaker, amended bills/credits/disputes, and move-out settlement PDFs).
3. **Australian Banking API & Multi-Channel Transaction Reconciliation** (native free **Up Bank API v1** with HMAC webhooks + Up Essentials Saver / 2Up support; regulated 2026 **CDR Representative bridges** via **BankSync** / **Redbark** / **SimpleFIN** / **PocketSmith** with 12-month CDR Rule 4.14 renewal reminders; mandatory zero-cost **OFX/QFX/CSV/PDF importer** + DKIM-verified Westpac/NAB/St.George bank alert emails + Android HA Companion `last_notification` / iOS 27 Shortcuts webhooks; hard prohibition of screen-scraping under **ASIC ePayments Code Clause 12.2**; fail-closed Mixed-Account Privacy Quarantine).
4. **Household Operations, Chores, Consumables & Tenancy Governance** (peer-oriented rotating chores with skip/swap/away-mode, shared consumables synced with HA `todo.*`, resident directory & onboarding/offboarding, maintenance issue tracker, house rules, noticeboard/polls, shared calendar).
5. **Home Assistant Native Smart-Home Superpowers** (HA Ingress UI with `panel_admin: false` & `X-Remote-User-Id` RBAC, opt-in `:8098` external portal for low-tech/non-HA housemates, wall-tablet kiosk mode, Companion App actionable notifications, MQTT Discovery in Phase 1, optional HACS Companion Integration in Phase 2 for native `calendar`/`todo`/Assist voice/Energy Dashboard historical backfill, opt-in coarse-grained presence, NFC tags, and sub-meter utility attribution).

### Reconciled Technology Stack Decisions (From Step 0 Survey)
| Layer | Canonical Choice | Reconciled Rationale |
|---|---|---|
| **Packaging & Runtime** | Multi-arch (`aarch64`, `amd64`) OCI image (`ghcr.io/<org>/sharehouse`), `Dockerfile` (`FROM ghcr.io/home-assistant/base:3.24`), `init: false` (S6-Overlay v3), custom `apparmor.txt`, NO `build.yaml` / `codenotary` | Conforms to HA 2025.12 32-bit drop, Supervisor 2026.04 `build.yaml` deprecation, and achieves maximum **8/8 Supervisor Security Rating**. |
| **Backend** | Python 3.12+ · **FastAPI** · **SQLAlchemy 2.0 / SQLModel** · **Alembic** · **APScheduler / asyncio** | Single-process ≤ 120 MB idle / ≤ 300 MB peak RAM on HA Green (4 GB / 32 GB eMMC) and RPi 4 (2–4 GB); best-in-class PDF/OCR/email/LLM ecosystem and HA community alignment. |
| **PDF / Decryption / OCR** | **`pdfplumber` (MIT) + `pikepdf` (MPL-2.0) + `pypdfium2` (Apache-2.0)** + `pyzbar`/`zxing-cpp` (EPC/Swiss QR) + **Tesseract 5** (1-thread, ≤ 300 DPI default) + optional **RapidOCR (ONNX)** | Reconciled Survey 2 & 3: explicitly **excludes AGPL-3.0 `PyMuPDF`** to preserve permissive MIT/Apache licensing, and excludes RAM-heavy `Docling`/`PaddleOCR` inside Pi containers. |
| **Frontend** | **React 19 + TypeScript + Vite (`base: './'`) + Tailwind CSS + shadcn/ui** static SPA served by FastAPI | 0 MB extra Node runtime RAM; safely injects escaped `X-Ingress-Path` & supports HA 2026.8 iframe safe-area handling. |
| **Database & Storage** | **SQLite (WAL mode)** in `/data/sharehouse.db` + AES-256-GCM secret vault in `/data/vault.db` + `/data/attachments/` (optional PostgreSQL DSN) | Zero install friction; protected by `backup: cold` (`timeout: 30`) in v1.0 (and optional `backup: hot` + `backup_pre` `VACUUM INTO` in v1.1) to prevent WAL backup corruption. |
| **HA Integration** | **Phased Hybrid**: Phase 1 Core REST/WS API + `services: ["mqtt:want"]` MQTT Discovery; Phase 2 optional HACS Companion Integration (`discovery: ["sharehouse"]`) | Rejects transient REST `POST /core/api/states/*`; delivers immediate zero-HACS install value in v1.0 while unlocking native `calendar`/`todo`/Assist/Energy backfill/`my.home-assistant.io` OAuth2 in Phase 2. |

### Authoritative Survey Inputs
- Survey 1 (HA App Specs): `/home/antigravity/.agents/teamwork/teamwork_preview_spec_miner_survey_1/handoff.md` and `ha_addon_spec_reference.md`
- Survey 2 (Email, Bill Parsing & Privacy): `/home/antigravity/.agents/teamwork/teamwork_preview_spec_miner_survey_2/handoff.md`
- Survey 3 (Domain, Competitors, UX & Stack): `/home/antigravity/.agents/teamwork/teamwork_preview_explorer_survey_3/handoff.md`
- Survey 4 (Australian Banking APIs & Reconciliation): `/home/antigravity/.agents/teamwork/teamwork_preview_spec_miner_survey_4/handoff.md`

---

## Code Layout

All planning, research, architecture, specification, and verification deliverables live in `/home/antigravity` (NEVER inside `.agents/teamwork/`):

```text
/home/antigravity/
├── PROJECT.md                                         # Global project index (Project Orchestrator)
├── README.md                                          # Executive overview & master deliverable guide (M1)
├── TEST_INFRA.md                                      # Verification track methodology & test index (E2E Track)
├── TEST_READY.md                                      # Verification suite completion signal (E2E Track)
├── docs/
│   ├── 01-research-and-product-vision.md              # Market/competitor/HA ecosystem research & feature roadmap (M1)
│   ├── 02-user-personas-ux-and-governance.md          # Personas, anti-surveillance trust model, UX wireframes, house ops (M1)
│   ├── 03-ha-addon-platform-architecture.md           # 2026 HA App packaging, Ingress, HA APIs, MQTT/HACS, hardware & backup (M2)
│   ├── 04-security-privacy-and-auth.md                # Dual-listener auth/RBAC, secret vault, PII gateway, threat model, audit log (M2)
│   ├── 05-email-ingestion-and-bill-parsing.md         # Email channels, OAuth2 realities, 4-stage bill parsing pipeline, HITL queue (M3)
│   ├── 06-financial-ledger-and-splitting-engine.md    # Double-entry ledger, arrears protection, proration, Hamilton rounding, settlements (M3)
│   ├── 07-australian-banking-and-reconciliation.md    # AU bank APIs, CDR/Open Banking, 2026 bridges, non-API fallbacks, NPP/BPAY matching (M4)
│   ├── 08-data-model-and-api-contracts.md             # Canonical DB schema guide, REST/Webhook API guide, MQTT/HA event specs, SPA Ingress guide (M5)
│   └── 09-implementation-roadmap-and-testing-plan.md  # Phased build plan, milestones, risk register, Pi/HA Green benchmark & verification plan (M5)
├── specs/
│   ├── config.yaml                                    # Canonical 2026 Home Assistant App manifest (M2)
│   ├── apparmor.txt                                   # Custom AppArmor profile targeting 8/8 security rating (M2)
│   ├── repository.yaml                                # HA App Store repository manifest (M2)
│   ├── bill-extraction.schema.json                    # JSON Schema (Draft 2020-12) for ExtractedBill output (M3)
│   ├── vendor-template-example.yaml                   # Example AU utility deterministic YAML parsing template (M3)
│   ├── bank-transaction-event.schema.json             # JSON Schema (Draft 2020-12) for unified BankTransactionEvent bus (M4)
│   ├── schema.sql                                     # Executable SQLite 3 DDL with WAL pragmas, constraints & append-only audit triggers (M5)
│   └── openapi.yaml                                   # OpenAPI 3.1.0 REST & Webhook API specification (M5)
└── tests/                                             # Opaque-box E2E verification & consistency suite (E2E Track)
    ├── conftest.py
    ├── test_tier1_deliverables_and_schemas.py         # Tier 1: Deliverable presence, syntax, schema & spec validity
    ├── test_tier2_boundaries_and_invariants.py        # Tier 2: Accounting/Hamilton/proration/dedup/security boundary invariants
    ├── test_tier3_cross_document_contracts.py         # Tier 3: Cross-module contract alignment, terminology & link integrity
    ├── test_tier4_end_to_end_scenarios.py             # Tier 4: Real-world AU share-house lifecycle scenarios & full feature traceability
    └── test_tier5_adversarial_and_competitive.py      # Tier 5: White-box adversarial hardening & competitive-superiority verification
```

**Exclusive Write Ownership**:
- **M1**: `README.md`, `docs/01-research-and-product-vision.md`, `docs/02-user-personas-ux-and-governance.md`
- **M2**: `docs/03-ha-addon-platform-architecture.md`, `docs/04-security-privacy-and-auth.md`, `specs/config.yaml`, `specs/apparmor.txt`, `specs/repository.yaml`
- **M3**: `docs/05-email-ingestion-and-bill-parsing.md`, `docs/06-financial-ledger-and-splitting-engine.md`, `specs/bill-extraction.schema.json`, `specs/vendor-template-example.yaml`
- **M4**: `docs/07-australian-banking-and-reconciliation.md`, `specs/bank-transaction-event.schema.json`
- **M5**: `docs/08-data-model-and-api-contracts.md`, `docs/09-implementation-roadmap-and-testing-plan.md`, `specs/schema.sql`, `specs/openapi.yaml`
- **E2E Verification Track**: `TEST_INFRA.md`, `TEST_READY.md`, `tests/*`
- **M6 (Final Milestone)**: Read/fix across `README.md`, `docs/*`, `specs/*` after M1–M5 and `TEST_READY.md` are complete.

---

## Feature Inventory

Every feature from `ORIGINAL_REQUEST.md` and Surveys 1–4 is explicitly assigned to a milestone (zero unassigned features):

| # | Feature | Description | Milestone | Source |
|---|---------|-------------|-----------|--------|
| F01 | Competitive & HA Ecosystem Gap Analysis | Analysis of 17+ standalone apps (Splitwise, Tricount, Splid, Spliit, Flatastic, Flatify, OurHome, Nipto, Tody, Sweepy, Donetick, Grocy, Homebox, Actual, Firefly III, Cozi, PocketSmith) & HA tools (ChoreOps, Chore Helper, Bring!, Energy Dashboard, Lock Code Manager) | M1 | Survey 3 |
| F02 | Phased Share-House Feature Roadmap | Prioritized Core MVP (v1.0), v1.1 Growth, and v2.0 Advanced feature matrix with conflict-driver rationale | M1 | Survey 3, Request |
| F03 | User Personas & Low-Tech Adoption Path | 5 personas (Head Tenant, Regular Housemate, Casual/Low-Tech Housemate, Landlord, Incoming/Outgoing) with zero-HA-friction email digests, wall-tablet kiosk, and external portal journeys | M1 | Survey 3, Survey 1 |
| F04 | Anti-Surveillance & Interpersonal Trust Model | Opt-in/symmetric visibility, coarse-grained presence only, human-confirmed billing, non-punitive tone, immutable audit trails (grounded in ACM CSCW 2024 & Aalborg 2025) | M1 | Survey 3 |
| F05 | Peer Chore Rotation, Consumables & Tenancy Ops | Rotating effort-weighted chores with skip/swap/away-mode, shared consumables (`todo.*` + "Bought It" auto-split), resident onboarding/offboarding, maintenance tickets, house rules, polls, shared calendar | M1 | Survey 3 |
| F06 | UI/UX Information Architecture & Wireframes | Mobile-first HA Ingress sidebar UI, kitchen wall-tablet kiosk mode, 5-minute onboarding wizard, HITL bill review screen, move-out settlement view, HA 2026.8 iframe safe-area support | M1 | Survey 3, Survey 1 |
| F07 | 2026 HA App Packaging & Manifest Spec | `config.yaml` (`arch: [aarch64, amd64]`, `init: false`, `panel_admin: false`, `ingress_stream: true`, `app_config`, `watchdog`, `tmpfs`, no `build.yaml`/`codenotary`), `repository.yaml`, S6-Overlay v3, 8/8 security rating | M2 | Survey 1 |
| F08 | Custom AppArmor Profile & Container Hardening | Custom `apparmor.txt` (+1 security rating), non-root execution with `0600` `options.json` handling, zero `host_network`, minimal capabilities | M2 | Survey 1 |
| F09 | Dual-Listener Auth & Multi-Resident RBAC | Strict `:8099` Ingress (`172.30.32.2` allowlist, fail-closed `X-Remote-User-Id`, Core WS `config/auth/list` admin check) isolated from opt-in `:8098` external portal (passkey/invite/magic-link + optional `auth_api` with `X-Supervisor-Token`) and 4 roles (`admin`, `member`, `guest`, `former_tenant`) | M2 | Survey 1 |
| F10 | Phased Hybrid HA Ecosystem Integration | Phase 1: Core REST/WS API (`person.*`, meters, actionable notifications with `context.user_id` check, custom `sharehouse_*` events) + `services: ["mqtt:want"]` MQTT Discovery (Device + Child Devices); Phase 2: optional HACS Companion Integration (`calendar`, `todo`, Assist intents, Energy Dashboard `async_add_external_statistics`, `my.home-assistant.io/redirect/oauth`) | M2 | Survey 1, Survey 3 |
| F11 | Hardware Resource Budgets & SQLite Backup Safety | HA Green (4 GB / 32 GB eMMC) & RPi 4 (2–4 GB) budgets (≤ 120 MB idle / ≤ 300 MB peak RAM); `backup: cold` (`timeout: 30`) in v1.0 and `backup: hot` + `backup_pre` `VACUUM INTO` in v1.1 | M2 | Survey 1, Survey 3 |
| F12 | Encrypted Secret Vault, Audit Log & Threat Model | AES-256-GCM `/data/vault.db` (never plaintext `options.json`), append-only `AuditEvent` log bound to HA user ID, configurable raw PDF/EML retention TTLs, STRIDE threat model | M2 | Survey 1, Survey 2 |
| F13 | Multi-Channel Email Ingestion Architecture | Tier 1 Dedicated house mailbox IMAP/TLS + App Password (`(mailbox, UIDVALIDITY, UID)` watermark + 14-min IDLE watchdog); Tier 2 Microsoft Graph Device Code Flow + `messages/delta`; Tier 3 Cloudflare Email Workers (R2/KV poll or HMAC webhook) & BYO-GCP Gmail API (7-day Testing trap guardrail, `historyId` 404 recovery) | M3 | Survey 2, Survey 1 |
| F14 | 4-Stage Cascading Bill Parsing Pipeline | Stage 1 Triage/SPF-DKIM-DMARC/3-layer dedup; Stage 2 HTML unwrapping + `pikepdf` encrypted-PDF vault + MIT `pdfplumber` + EPC/Swiss QR decoder + serialized 1-thread Tesseract/RapidOCR; Stage 3 YAML templates → LAN Ollama → PII-redacted Cloud LLM; Stage 4 Invariants, anomaly detection & HITL review queue | M3 | Survey 2, Survey 1 |
| F15 | Australian Utility & Regional Bill Schema | Canonical `ExtractedBill` JSON Schema supporting AU BPAY (`biller_code`, fixed vs variable `crn`), `NMI`, `MIRN`/`DPI`, 10% GST vs GST-free water/council (`gst_cents == 0`), meter read type (`actual`/`estimated`), plus international IBAN/QR fields | M3 | Survey 2, Survey 4 |
| F16 | Local Reversible PII Redaction Gateway | Pre-Cloud-LLM fail-closed redactor using household DB entity dictionary + regex/checksums (names, address, IBAN/BSB/CRN/account) with ephemeral reversible tokens | M3 | Survey 2 |
| F17 | Double-Entry Ledger & Arrears Anti-Double-Counting | Append-only 64-bit integer minor-unit double-entry ledger (`JournalEntry`/`LedgerLine`), separating `new_charges` from `previous_balance` & `payments_received` to prevent arrears double-charging | M3 | Survey 2 |
| F18 | Occupancy Proration, Hamilton Rounding & Settlements | Day-overlap occupancy proration (explicit vacancy policy), equal/room-weight/fixed/percentage/sub-meter rules, Hamilton largest-remainder cent allocation with rotating cent-debt tie-breaker, amended bills/credit notes/disputes, debt simplification, move-out final settlement PDF | M3 | Survey 2, Survey 3 |
| F19 | Exhaustive Australian Bank API & Aggregator Matrix | Verified comparison of Up Bank, Big 4 (CBA, NAB, ANZ/ANZ Plus, Westpac), Macquarie, ING, ubank, mutuals, Wise, Revolut, PayPal, business banks, UK neobanks, plus 15+ aggregators & explicit exclusions (Plaid, SimpleFIN native, GoCardless BAD closed July 2025, Akahu, Frollo, Buxfer) | M4 | Survey 4, Request |
| F20 | Australian CDR Regulatory & Personal-Use Bridge Analysis | ACCC/OAIC CDR framework, A$50k–$100k/yr ADR barrier, Jan 2026 Scenario 1(b) CDR Representative pathway (**BankSync** A$10/mo, **Redbark** A$19/mo pass-through + SimpleFIN, **PocketSmith** A$14.95/mo), and CDR Rule 4.14 12-month consent renewal tracking | M4 | Survey 4, Request |
| F21 | Native Up Bank API v1 & Dedicated House Account Design | Up Bank PAT + HMAC-SHA256 webhooks (`TRANSACTION_CREATED`/`SETTLED`/`DELETED`) + polling fallback, `%2B` timezone encoding, `HELD`→`SETTLED` idempotency, **Up Essentials Saver** (Aug 2026) & **2Up PayID** (Dec 2025) dedicated share-house setup guide | M4 | Survey 4, Request |
| F22 | Zero-Cost AU Non-API Ingestion & ePayments Code Ban | Mandatory AU OFX/QFX/CSV/PDF importer (incl. CommBank CSV-only & running-balance same-day dedup), DKIM-verified Westpac/NAB/St.George alert emails, Android HA Companion `last_notification` allowlist & iOS 27 Shortcuts webhook, and hard ban on screen-scraping (**ASIC ePayments Code Clause 12.2**) | M4 | Survey 4, Survey 2 |
| F23 | Unified `BankTransactionEvent` Bus & AU Payment Rail Matching | Canonical `BankTransactionEvent` JSON Schema, cross-source deduplication (`email_alert`/`mobile_hook` upgraded by `bank_api`/`file_import` within ±3d), NPP/Osko/PayID 280-char memo + subset-sum lump-sum matching, BPAY/Direct Debit/PayTo bill auto-settlement, Fail-Closed Mixed-Account Privacy Quarantine | M4 | Survey 4, Survey 2 |
| F24 | Canonical SQLite DDL & Data Model Specification | Executable `specs/schema.sql` covering residents, occupancies, rooms, email accounts, ingested emails, bills, journal entries, ledger lines, cent-debt counters, bank connections, bank transactions (private quarantine vs shared), reconciliation links, chores, consumables, maintenance, polls, vault, and append-only audit log triggers | M5 | All Surveys |
| F25 | OpenAPI 3.1 REST, Webhook, MQTT & HA Event Contracts | Complete `specs/openapi.yaml` + MQTT Discovery payloads, HA `sharehouse_*` events, Companion App actionable notification schemas, and React 19/Vite `X-Ingress-Path` frontend architecture | M5 | All Surveys |
| F26 | Phased Implementation Roadmap, Risk Register & Verification Plan | Sprint-by-sprint build plan (v1.0 → v1.1 → v2.0), architectural risk register & mitigations, HAOS/RPi4/HA Green benchmark protocol, and test/CI strategy | M5 | All Surveys |
| F27 | Automated E2E Acceptance & Consistency Verification (Tiers 1–4) + Tier 5 Adversarial & Competitive-Superiority Hardening | Opaque-box verification suite validating all docs, JSON Schemas, SQL DDL, OpenAPI 3.1, HA manifests, financial math & dedup invariants, cross-doc links, and 100% feature coverage, followed by white-box Tier 5 adversarial gap hardening AND head-to-head Competitive-Superiority Audit & Gap-Closure ensuring every dimension surpasses Splitwise, Tricount, Splid, Flatastic, Cozi, Grocy, Actual Budget, Homebox, PocketSmith, Firefly III, Donetick, and HA tools | M6 (E2E Track + Final) | Project Pattern, Follow-up 2026-12-05 |

---

## Milestones

| # | Name | Scope | Dependencies | Status |
|---|------|-------|--------------|--------|
| M1 | Product Vision, Research & UX Governance | `README.md`, `docs/01-research-and-product-vision.md`, `docs/02-user-personas-ux-and-governance.md` (F01–F06) | Survey Complete | DONE (`b41281c65205ecb852f53d31141afa12`, Iter 2 PASS 5/5) |
| M2 | HA App Platform, Security & Auth Architecture | `docs/03-ha-addon-platform-architecture.md`, `docs/04-security-privacy-and-auth.md`, `specs/config.yaml`, `specs/apparmor.txt`, `specs/repository.yaml` (F07–F12) | Survey Complete | DONE (`3b0bd80ffb20ae0a463e246c619e8637`, Iter 2 PASS 5/5) |
| M3 | Email Ingestion, Bill Parsing & Accounting Engine | `docs/05-email-ingestion-and-bill-parsing.md`, `docs/06-financial-ledger-and-splitting-engine.md`, `specs/bill-extraction.schema.json`, `specs/vendor-template-example.yaml` (F13–F18) | Survey Complete | DONE (`4fb4913f3ff973927d29d07761d6a14f`, Iter 3 PASS 5/5) |
| M4 | Australian Banking APIs & Reconciliation Architecture | `docs/07-australian-banking-and-reconciliation.md`, `specs/bank-transaction-event.schema.json` (F19–F23) | Survey Complete | DONE (`2da7b86e893c91048504973f4d039d0c`, Iter 2 PASS 5/5) |
| M5 | Canonical Data Model, API Contracts & Implementation Roadmap | `docs/08-data-model-and-api-contracts.md`, `docs/09-implementation-roadmap-and-testing-plan.md`, `specs/schema.sql`, `specs/openapi.yaml` (F24–F26) | M1, M2, M3, M4 | DONE (`f694257ef060882532e53c8ae027b12c` Gen2, Iter 2 PASS 5/5) |
| E2E | E2E Verification & Consistency Track (Parallel) | `TEST_INFRA.md`, `tests/*`, `TEST_READY.md` (Tiers 1–4 requirement-driven verification suite) | Survey Complete | DONE (`d11834661a5cfdb0a40db796c25009c8` Gen3, Iter 7 PASS 5/5; `TEST_READY.md` published, 125 tests) |
| M6 | Final Milestone: E2E Pass (Tiers 1–4) + Tier 5 Adversarial & Competitive-Superiority Hardening | Pass 100% of E2E Tiers 1–4 sequentially, then run Tier 5 white-box adversarial hardening + Head-to-Head Competitive-Superiority Audit & Gap-Closure (surpassing all competitors) & Whole-Project Audit (F27) | M5, E2E (`TEST_READY.md`) | DONE (`8f939d08`/`d7f88c08`/`77d48fd6` Gen3, Tiers 1–5 PASS `137/137`: `43+41+10+31+12`; `57` tables, `29` triggers, `142` OpenAPI paths, `166` schemas; Whole-Project Auditor `CLEAN`, 5/5 PASS) |

---

## Interface Contracts

All milestones (M1–M5) and the E2E Verification Track MUST adhere strictly to these canonical cross-module contracts:

### 1. Home Assistant App & Network Identity Contract (M2 ↔ M1, M3, M4, M5, E2E)
- **App Slug**: `sharehouse`
- **Supported Architectures**: `["aarch64", "amd64"]` ONLY (no 32-bit `armv7`/`armhf`/`i386`).
- **Ingress Listener**: Port `8099` (`ingress: true`, `ingress_port: 8099`, `ingress_stream: true`, `panel_admin: false`). Accepts ONLY source IP `172.30.32.2`. Primary identity header: `X-Remote-User-Id` (fail closed `401`/`403` if absent; never key on `X-Remote-User-Name`).
- **Optional External Portal Listener**: Port `8098` (`ports: {"8098/tcp": null}` — disabled by default). Independent session/passkey/invite auth (plus optional `auth_api` using `X-Supervisor-Token` header); NEVER trusts `X-Remote-User-*` headers.
- **Persistent Paths**: `/data/sharehouse.db` (SQLite WAL), `/data/vault.db` (AES-256-GCM encrypted secrets), `/data/attachments/` (raw bill PDFs/receipts), `/share/sharehouse/bank_imports/` (watch folder for OFX/CSV/PDF bank statements).
- **Backup Mode**: `backup: cold`, `timeout: 30` in v1.0 `specs/config.yaml` (with v1.1 `backup: hot` + `backup_pre` `VACUUM INTO` documented as optional upgrade).
- **Security Rating Target**: `8 / 8` (`5` base + `2` ingress + `1` custom `apparmor.txt`; `host_network: false`; no `hassio_role: manager/admin`).
- **RBAC Roles**: `admin` (head tenant / HA admin), `member` (active housemate), `guest` (time-bounded read-only), `former_tenant` (read-only settlement ledger).
- **API Base Path**: `/api/v1` (relative to `X-Ingress-Path` when served behind Ingress).
- **Health Endpoint**: `GET /api/v1/health` (and `/api/health` alias for `watchdog: "http://[HOST]:[PORT:8099]/api/health"`).

### 2. Canonical `ExtractedBill` Contract (M3 ↔ M4, M5, E2E)
Defined formally in `specs/bill-extraction.schema.json` (JSON Schema Draft 2020-12):
- Required core fields: `schema_version`, `vendor_name`, `category` (`electricity`|`gas`|`water`|`internet`|`rent`|`council_rates`|`insurance`|`streaming`|`consumables`|`other`), `currency` (ISO 4217, e.g., `"AUD"`), `issue_date` (ISO 8601 date), `due_date`, `period_start`, `period_end`, `new_charges_cents` (int64), `previous_balance_cents` (int64), `payments_received_cents` (int64), `adjustments_credits_cents` (int64), `tax_cents` (int64, `>= 0` allowing `0` for GST-free AU water/council), `total_amount_due_cents` (int64), `meter_read_type` (`actual`|`estimated`|`not_applicable`), `payment_method` (`manual`|`autopay`|`direct_debit`|`payto`), `extraction_tier` (`template`|`qr_deterministic`|`local_llm`|`cloud_llm`|`manual`), `confidence_score` (`0.0`–`1.0`), `validation_status` (`PASS`|`WARN`|`FAIL`), `payment_refs` (object with optional `bpay_biller_code`, `bpay_crn`, `bpay_crn_type` [`fixed`|`variable`], `bsb`, `account_number`, `payid_type`, `payid_value`, `iban`, `epc_qr_ref`, `qrr_ref`), `utility_identifiers` (optional `nmi`, `mirn_dpi`, `account_ref`, `invoice_number`), `usage` (optional `quantity`, `unit` [`kWh`|`MJ`|`kL`|`L`|`GB`]).
- **Accounting Invariant**: `previous_balance_cents - payments_received_cents + new_charges_cents + adjustments_credits_cents == total_amount_due_cents`. Default splittable principal = `new_charges_cents + adjustments_credits_cents` (NEVER blindly `total_amount_due_cents` when `previous_balance_cents > 0`).

### 3. Canonical `BankTransactionEvent` Bus Contract (M4 ↔ M3, M5, E2E)
Defined formally in `specs/bank-transaction-event.schema.json` (JSON Schema Draft 2020-12):
- Shared by ALL ingestion adapters: Up Bank API (`up_api`), CDR bridges (`banksync`, `redbark`, `pocketsmith`, `simplefin`), file imports (`ofx_import`, `csv_import`, `pdf_import`), DKIM-verified alert emails (`email_alert`), and mobile push hooks (`android_notification`, `ios_shortcut`).
- Required fields: `schema_version`, `event_id` (UUID), `external_tx_id` (nullable string; provider ID or `<FITID>`), `dedup_hash` (SHA-256 hex), `source_adapter` (enum above), `trust_level` (`authoritative_api`|`authoritative_file`|`verified_dkim_email`|`tentative_push`|`unverified_quarantine`), `status` (`HELD`|`PENDING_TENTATIVE`|`SETTLED`|`DELETED`), `account_id`, `direction` (`credit`|`debit`), `amount_cents` (int64 > 0), `currency` (ISO 4217), `occurred_at` (ISO 8601 UTC), `settled_at` (nullable ISO 8601 UTC), `running_balance_cents` (nullable int64), `counterparty_name` (nullable string), `description` (string, preserving up to 280-char NPP/Osko memos), `payment_rail` (`npp_osko`|`payid`|`bpay`|`becs_direct_debit`|`payto`|`card`|`internal`|`unknown`), `bpay_biller_code` (nullable), `bpay_crn` (nullable), `osko_reference` (nullable), `visibility_scope` (`PRIVATE_QUARANTINE`|`SHARED_HOUSE` — defaults strictly to `PRIVATE_QUARANTINE` on mixed accounts!).
- **Cross-Source Upgrade Rule**: `tentative_push` / `verified_dkim_email` events match and upgrade into `authoritative_api` / `authoritative_file` within `±3 days` on `(account_id, direction, amount_cents, ref_similarity)` without double-posting.

### 4. Financial Ledger & Splitting Invariants (M3 ↔ M4, M5, E2E)
- All monetary columns are 64-bit signed integers in minor units (`*_cents`); zero IEEE 754 floats for currency.
- Every `journal_entries` record has `SUM(debit_cents) == SUM(credit_cents)` enforced at application & DB level; posted entries are immutable (amendments post reversing + replacement entries).
- Cent allocation uses **Hamilton (Largest Remainder) Method** with a persisted per-housemate `cent_debt_micro_units` / rotating tie-breaker so `SUM(share_cents) == principal_cents` and 12-month rounding bias converges to `0`.
- Occupancy proration computes day-by-day overlap across `[period_start, period_end]` with explicit house-configured vacancy policy (`absorb_by_active`|`charge_house_fund`|`charge_landlord`).

### 5. Home Assistant Event & MQTT Discovery Contract (M2 ↔ M1, M3, M4, M5, E2E)
- **Custom HA Events**: `sharehouse_bill_received`, `sharehouse_bill_needs_review`, `sharehouse_bill_approved`, `sharehouse_bill_due`, `sharehouse_payment_matched`, `sharehouse_payment_confirmed`, `sharehouse_chore_due`, `sharehouse_chore_completed`, `sharehouse_cdr_consent_expiring`, `sharehouse_arrears_detected`.
- **MQTT Discovery Base Topic**: `homeassistant/<component>/sharehouse_<object_id>/config` (Parent Device `sharehouse_hub` + Child Devices `sharehouse_resident_<id>`).
- **Actionable Notification Action ID Format**: `SH_<DOMAIN>_<ENTITY_ID>_<ACTION>` (e.g., `SH_BILL_42_MARK_PAID`, max 3 actions for Android compatibility; handler verifies `event.context.user_id`).

### 6. Documentation Quality & Integrity Standards (All Milestones)
- Zero placeholder text (`TODO`, `TBD`, `FIXME`, `lorem ipsum`, `[insert ...]`).
- Every external claim, API limit, legal rule, and pricing figure must trace to verified Survey 1–4 sources (with URLs preserved).
- All relative Markdown links across `README.md` and `docs/*.md` must resolve to existing files in `/home/antigravity`.
- All machine-readable specs (`specs/*.yaml`, `specs/*.json`, `specs/*.sql`, `specs/apparmor.txt`) must parse cleanly with standard parsers (`PyYAML`, `jsonschema`, `sqlite3`, `openapi` validation).
