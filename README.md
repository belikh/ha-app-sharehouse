<p align="right">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/belikh/design/latest/packages/graphics/logo/jupiter-logo-dark.svg">
    <img alt="jupiter.au" src="https://raw.githubusercontent.com/belikh/design/latest/packages/graphics/logo/jupiter-logo-light.svg" width="260">
  </picture>
</p>

# ShareHouse: Home Assistant App for Share House Management

> **Status**: Shipped on the Home Assistant App Store (`ghcr.io/belikh/sharehouse`, Repo ID `d49a5b82`) · **App Slug**: `sharehouse` · **Platforms**: Home Assistant OS (`2026.2+`, `aarch64` / `amd64`) & Standalone Docker Compose · **Supervisor Security Rating**: `8 / 8` (AppArmor enforced)

**ShareHouse** is a local-first, zero-subscription **Share House Operating System** shipped as a native **Home Assistant App (Add-on)** (noting Home Assistant 2026.2's UI rename of Add-ons to **"Apps"** while Supervisor API paths `/addons` and `/store/addons` remain unchanged). It brings email bill capture, arrears-safe double-entry splitting, and Australian banking reconciliation into one container. It also covers peer household operations (chores, shared consumables, condition reports, inspection checklists, tenancy governance) and opt-in Home Assistant integration.

## Quick Install

### 1. Home Assistant OS (App Store)

Add the ShareHouse repository directly through My Home Assistant:

[![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fbelikh%2Fha-app-sharehouse)

Or add it manually in Home Assistant:

1. Open **Settings > Apps > App Store**, open the top-right menu, and select **Repositories**.
2. Add `https://github.com/belikh/ha-app-sharehouse` (Supervisor derives Repo ID `d49a5b82`).
3. Install **ShareHouse** (`ghcr.io/belikh/sharehouse`, multi-arch `aarch64` / `amd64`, **8 / 8** security rating).
4. Set your local IANA timezone (for example `Australia/Brisbane` or `Australia/Sydney`) in the app **Configuration** tab and start the app.
5. Open **ShareHouse** from the Home Assistant sidebar to run the first-boot onboarding wizard.

See [sharehouse/README.md](sharehouse/README.md), [sharehouse/DOCS.md](sharehouse/DOCS.md), and [sharehouse/CHANGELOG.md](sharehouse/CHANGELOG.md) for app configuration, Gmail OAuth 2.0 PKCE setup, vault key modes, and release notes.

### 2. Optional Phase 2 HACS Companion Integration

For native Home Assistant `sensor`, `calendar`, and `todo` entities, Assist voice intents, and Energy Dashboard historical backfill (`async_add_external_statistics`), install the optional HACS Companion Integration (`custom_components/sharehouse/`, registered via `hacs.json` at the repository root). It connects to the app's unmapped container-internal Core Integration port `:8097` using a vaulted `Authorization: Bearer` token and never sends `X-Remote-User-*` headers, keeping `:8099` Ingress locked strictly to `172.30.32.2`.

### 3. Standalone Docker Compose Mode (No Supervisor Required)

Home Assistant Container users and standalone Docker hosts can run `ghcr.io/belikh/sharehouse` using `docker-compose.standalone.yml` and `.env.standalone.example`:

```sh
cp .env.standalone.example .env
docker compose -f docker-compose.standalone.yml up -d
```

Setting `STANDALONE_MODE=true` starts ShareHouse with zero Supervisor dependency, enables the `:8098` web portal (`mem_limit: 512m`, `/tmp` tmpfs, persistent `/data` and `/share` volumes), and optionally connects to Home Assistant Core via `HA_URL` and `HA_LONG_LIVED_TOKEN`.

### Why ShareHouse Exists

Empirical research from a Nationwide UK survey of over 2,000 shared-housing residents shows that **83%** of housemates experience domestic disagreements. The main causes are **cleaning (60%)**, **food and shared supplies (33%)**, **utility bills (30%)**, **borrowing belongings (29%)**, **noise (18%)**, **money fairness (18%)**, and **overnight guests (17%)**.

Existing tools miss core share-house needs. Cloud splitters such as Splitwise restrict free accounts to 3–4 expenses a day with ads and lack utility email parsing or household operations. Legacy roommate apps such as OurHome were discontinued, while self-hosted ERPs such as Grocy impose heavy master-data entry and lost their maintained HACS integration in May 2025. Home Assistant chore integrations such as ChoreOps (`v1.0`, March 2026) enforce parent/child approval hierarchies that do not fit peer adult households.

Australian share houses also face clear legal boundaries around bank connectivity. Sharing banking passwords for screen scraping breaches **ASIC ePayments Code Clause 12.2**. ShareHouse avoids credential scraping entirely by reconciling rent and bills through **Up Bank's free native API v1**, **regulated 2026 CDR Representative bridges**, and zero-cost **OFX/CSV/PDF + DKIM bank alert** fallbacks.

---

## High-Level 5-Pillar Architecture

```mermaid
flowchart TB
    subgraph ExtInputs["External Inputs & Channels"]
        Email["Email Channels (IMAP TLS, M365 Graph, CF Worker, BYO Gmail PKCE)"]
        UpBank["Up Bank API v1 (Free PAT + HMAC-SHA256 Webhooks)"]
        CDR["AU CDR Bridges (BankSync, Redbark + SimpleFIN, PocketSmith)"]
        BankFiles["Zero-Cost AU Feeds (OFX/CSV/PDF, DKIM Alerts, Mobile Push)"]
    end

    subgraph HAPlatform["Home Assistant OS Host (aarch64 / amd64)"]
        Supervisor["HA Supervisor Ingress (172.30.32.2 -> :8099, panel_admin: false)"]
        HACore["HA Core (REST/WS API, person.*, todo.*, notify.mobile_app_*, Energy)"]
        MQTT["Mosquitto Broker (Optional services: mqtt:want Discovery)"]

        subgraph ShareHouseApp["ShareHouse App Container (slug: sharehouse, S6 v3, 8/8 Security)"]
            Auth["Isolated Listeners & RBAC (:8099 Ingress · :8098 Portal · :8097 HACS)"]
            Pillar1["Pillar 1: Email Ingestion & 4-Stage Bill Parsing Pipeline"]
            Pillar2["Pillar 2: Double-Entry Ledger, Proration & Hamilton Splitting"]
            Pillar3["Pillar 3: AU Banking Bus (BankTransactionEvent) & Privacy Quarantine"]
            Pillar4["Pillar 4: Peer Chores, Shared Consumables & Tenancy Governance"]
            Pillar5["Pillar 5: HA Native Bridge (Events, Actionable Push, MQTT, Kiosk)"]
            Storage["SQLite WAL (/data/sharehouse.db) + AES-256-GCM Vault (/data/vault.db)"]
        end
    end

    subgraph Users["Residents & External Stakeholders"]
        HAMates["HA Residents (Mobile Ingress + Actionable Notifications)"]
        LowTech["Low-Tech Residents (Email Digests, Kitchen Kiosk, Opt-in :8098)"]
        Landlord["Landlord / Property Manager (Read-Only PDF & Email Packets)"]
    end

    Email --> Pillar1
    UpBank --> Pillar3
    CDR --> Pillar3
    BankFiles --> Pillar3

    Pillar1 -->|"ExtractedBill (HITL Review)"| Pillar2
    Pillar3 -->|"Reconciled Credits & BPAY Debits"| Pillar2
    Pillar2 <--> Storage
    Pillar1 --> Storage
    Pillar3 --> Storage
    Pillar4 <--> Storage

    Pillar5 <--> HACore
    Pillar5 <--> MQTT
    Supervisor --> Auth
    Auth --> Pillar1
    Auth --> Pillar2
    Auth --> Pillar4

    HAMates <--> Supervisor
    LowTech <--> Auth
    Pillar4 -->|"Exported Packets"| Landlord
```

### The Five Pillars at a Glance

| Pillar | Core Capabilities | Canonical Contract / Interface | Primary Documentation & Specs |
|---|---|---|---|
| **1. Automated Email Ingestion & Bill Parsing** | Dedicated house mailbox over IMAP/TLS + App Password (`UIDVALIDITY` watermark and 14-min IDLE watchdog), Microsoft Graph Device Code Flow, Cloudflare Email Workers, and BYO-GCP Gmail OAuth 2.0 PKCE (`gmail.readonly`). Uses a 4-stage parser (`pdfplumber`, `pikepdf`, `pypdfium2`, EPC/Swiss QR, 1-thread Tesseract 5), a local reversible PII redaction gateway, and a HITL review queue with original PDF preview. | `ExtractedBill` JSON Schema (`specs/bill-extraction.schema.json`), AU BPAY/NMI/MIRN/GST & EU IBAN/QR fields | [docs/05-email-ingestion-and-bill-parsing.md](docs/05-email-ingestion-and-bill-parsing.md), [specs/bill-extraction.schema.json](specs/bill-extraction.schema.json), [specs/vendor-template-example.yaml](specs/vendor-template-example.yaml) |
| **2. Double-Entry Financial Ledger & Splitting** | Append-only 64-bit integer minor-unit (`*_cents`) double-entry ledger with zero floating-point currency maths. Prevents carried-over arrears double-counting (`new_charges_cents + adjustments_credits_cents`), applies day-overlap occupancy proration with explicit vacancy policies, runs Hamilton largest-remainder rounding with rotating cent-debt, handles amended bills/credits/disputes, and exports move-out final settlement PDFs. | `SUM(debit_cents) == SUM(credit_cents)`, immutable `journal_entries` & `audit_events` | [docs/06-financial-ledger-and-splitting-engine.md](docs/06-financial-ledger-and-splitting-engine.md), [specs/schema.sql](specs/schema.sql) |
| **3. Australian Banking API & Payment Reconciliation** | Free native **Up Bank API v1** (`up_api`: PAT, HMAC-SHA256 webhooks, polling fallback, Up Essentials Saver & 2Up PayID pattern), plus regulated 2026 **CDR Representative bridges** (**BankSync** `banksync`, **Redbark** `redbark` + `simplefin`, **PocketSmith** `pocketsmith`) with 12-month CDR Rule 4.14 renewal tracking. Includes zero-cost **OFX/QFX/CSV/PDF** (`ofx_import`, `csv_import`, `pdf_import`), DKIM alert emails (`email_alert`), and mobile push hooks (`android_notification`, `ios_shortcut`), NPP/Osko/PayID & BPAY matching, a hard ban on screen scraping (**ASIC ePayments Code Clause 12.2**), and fail-closed `PRIVATE_QUARANTINE`. | `BankTransactionEvent` bus (`specs/bank-transaction-event.schema.json`), `±3 day` cross-source upgrade rule | [docs/07-australian-banking-and-reconciliation.md](docs/07-australian-banking-and-reconciliation.md), [specs/bank-transaction-event.schema.json](specs/bank-transaction-event.schema.json) |
| **4. Peer Household Ops, Governance & Anti-Surveillance UX** | Five personas mapped to four RBAC roles (`admin`, `member`, `guest`, `former_tenant`) plus zero-login Landlord packets, with anti-surveillance guardrails grounded in ACM CSCW 2024 and Aalborg 2025. Covers non-punitive rotating chores, shared consumables (`todo.*` sync + "Bought It" auto-split), onboarding/offboarding checklists, condition reports, inspection checklists, maintenance tracking, versioned house rules, polls, shared calendar, and zero-HA adoption paths. | Sensor-Binding Transparency Ledger, coarse binary presence only, zero-HA email/kiosk/`:8098` paths | [docs/01-research-and-product-vision.md](docs/01-research-and-product-vision.md), [docs/02-user-personas-ux-and-governance.md](docs/02-user-personas-ux-and-governance.md) |
| **5. HA Native Smart-Home Superpowers & Platform Security** | HA 2026.2 App packaging (`arch: [aarch64, amd64]`, `init: false`, S6-Overlay v3, custom `apparmor.txt`, **8/8 security rating**), isolated `:8099` Ingress (`172.30.32.2`, `panel_admin: false`, fail-closed `X-Remote-User-Id`), opt-in `:8098` external portal, and `:8097` HACS Companion port. Includes AES-256-GCM `/data/vault.db`, Core REST/WS + `mqtt:want` MQTT Discovery, Actionable Push (`SH_<DOMAIN>_<ENTITY_ID>_<ACTION>`), NFC tags, kitchen kiosk, and Energy Dashboard correlation. | `specs/config.yaml`, `specs/apparmor.txt`, `specs/openapi.yaml`, 10 `sharehouse_*` HA events, MQTT Discovery | [docs/03-ha-addon-platform-architecture.md](docs/03-ha-addon-platform-architecture.md), [docs/04-security-privacy-and-auth.md](docs/04-security-privacy-and-auth.md), [docs/08-data-model-and-api-contracts.md](docs/08-data-model-and-api-contracts.md), [specs/config.yaml](specs/config.yaml) |

---

## Master Deliverable Navigation

All architecture, specification, and verification documents follow the canonical paths in [PROJECT.md](PROJECT.md).

### A. Architecture & Planning Documents (`docs/`)

| # | Document | Path | Features | Scope & Contents |
|---|---|---|---|---|
| 01 | **Research & Product Vision** | [docs/01-research-and-product-vision.md](docs/01-research-and-product-vision.md) | F01, F02 | Empirical UK share-house conflict data (Nationwide 2,000+ survey), 17+ standalone app competitive matrix (incl. Cozi & PocketSmith), HA ecosystem gap analysis, market positioning, phased v1.0/v1.1/v2.0 roadmap, and technology stack rationale |
| 02 | **User Personas, UX & Governance** | [docs/02-user-personas-ux-and-governance.md](docs/02-user-personas-ux-and-governance.md) | F03, F04, F05, F06 | Five personas mapped to four RBAC roles, four zero-HA adoption paths, and six anti-surveillance guardrails (ACM CSCW 2024 & Aalborg 2025). Covers peer chores, consumables, tenancy ops, IA & role matrix, five wireframes, and HA 2026.8 iframe safe-area UX |
| 03 | **HA App Platform Architecture** | [docs/03-ha-addon-platform-architecture.md](docs/03-ha-addon-platform-architecture.md) | F07, F10, F11 | 2026.2 HA App packaging (`aarch64`/`amd64`, S6-Overlay v3, no `build.yaml`/`codenotary`), Ingress architecture, Phased Hybrid HA integration (Core REST/WS, `mqtt:want` MQTT Discovery, Phase 2 HACS), HA Green / RPi 4 hardware budgets, SQLite `backup: cold` & `VACUUM INTO` safety |
| 04 | **Security, Privacy & Auth** | [docs/04-security-privacy-and-auth.md](docs/04-security-privacy-and-auth.md) | F08, F09, F12 | Custom AppArmor (`8/8` security rating), strict dual-listener `:8099`/`:8098` isolation, `X-Remote-User-Id` RBAC, AES-256-GCM `/data/vault.db`, local reversible PII redaction gateway, append-only audit log, raw document retention TTLs, and STRIDE threat model |
| 05 | **Email Ingestion & Bill Parsing** | [docs/05-email-ingestion-and-bill-parsing.md](docs/05-email-ingestion-and-bill-parsing.md) | F13, F14, F15, F16 | Multi-channel email ingestion (IMAP `UIDVALIDITY`/14-min IDLE, M365 Graph Device Code, Cloudflare Email Workers, BYO-GCP Gmail 7-day guardrail), 4-stage cascading bill parser (`pdfplumber`/`pikepdf`/`pypdfium2`, encrypted PDF vault, EPC/Swiss QR, 1-thread Tesseract/RapidOCR), AU BPAY/NMI/MIRN/GST schema, HITL review queue |
| 06 | **Financial Ledger & Splitting Engine** | [docs/06-financial-ledger-and-splitting-engine.md](docs/06-financial-ledger-and-splitting-engine.md) | F17, F18 | Append-only int64 minor-unit double-entry ledger, carried-over arrears anti-double-counting, day-overlap occupancy proration & vacancy policies, Hamilton largest-remainder rounding with rotating cent-debt tie-breaker, amended bills/credit notes/disputes, debt simplification, move-out final settlement PDF |
| 07 | **Australian Banking & Reconciliation** | [docs/07-australian-banking-and-reconciliation.md](docs/07-australian-banking-and-reconciliation.md) | F19, F20, F21, F22, F23 | AU bank & aggregator matrix, ACCC/OAIC CDR analysis, 2026 CDR Representative bridges (BankSync, Redbark + SimpleFIN) & PocketSmith CDR API, and 12-month Rule 4.14 renewal. Covers native Up Bank API v1 (Up Essentials Saver/2Up), OFX/CSV/PDF + DKIM alerts + mobile push, ASIC Clause 12.2 ban, `BankTransactionEvent` bus, NPP/Osko/BPAY matching, and `PRIVATE_QUARANTINE` |
| 08 | **Data Model & API Contracts** | [docs/08-data-model-and-api-contracts.md](docs/08-data-model-and-api-contracts.md) | F24, F25 | Canonical SQLite schema guide, OpenAPI 3.1 REST & webhook guide, MQTT Discovery payloads (`homeassistant/<component>/sharehouse_<object_id>/config`), custom HA `sharehouse_*` events, and React 19 / Vite `X-Ingress-Path` SPA architecture |
| 09 | **Implementation Roadmap & Testing Plan** | [docs/09-implementation-roadmap-and-testing-plan.md](docs/09-implementation-roadmap-and-testing-plan.md) | F26 | Phased sprint-by-sprint build plan (`v1.0` → `v1.1` → `v2.0`), architectural risk register & mitigations, HAOS / HA Green / RPi 4 benchmark protocol, and CI/multi-arch verification strategy |

### B. Machine-Readable Specifications (`specs/`)

| Artifact | Path | Format / Standard | Role |
|---|---|---|---|
| **HA App Manifest** | [specs/config.yaml](specs/config.yaml) | HA Supervisor 2026 YAML | Canonical `sharehouse` manifest (`arch: [aarch64, amd64]`, `init: false`, `panel_admin: false`, `ingress_stream: true`, `backup: cold`, `timeout: 30`, `services: ["mqtt:want"]`, `ports: {"8098/tcp": null}`) |
| **AppArmor Profile** | [specs/apparmor.txt](specs/apparmor.txt) | AppArmor Profile | Custom container confinement profile achieving the maximum **8 / 8** Supervisor security rating |
| **Repository Manifest** | [specs/repository.yaml](specs/repository.yaml) | HA App Store YAML | Git repository registration manifest for the Home Assistant App Store |
| **Bill Extraction Schema** | [specs/bill-extraction.schema.json](specs/bill-extraction.schema.json) | JSON Schema Draft 2020-12 | Canonical `ExtractedBill` contract covering AU BPAY/NMI/MIRN/GST, EU IBAN/QR, arrears separation, confidence, and validation status |
| **Vendor Parsing Template** | [specs/vendor-template-example.yaml](specs/vendor-template-example.yaml) | YAML | Example deterministic Layer 3A parsing template for an Australian utility bill |
| **Bank Transaction Event Schema** | [specs/bank-transaction-event.schema.json](specs/bank-transaction-event.schema.json) | JSON Schema Draft 2020-12 | Unified `BankTransactionEvent` bus schema shared by Up API, CDR bridges, OFX/CSV/PDF imports, DKIM email alerts, and mobile push hooks |
| **Database Schema DDL** | [specs/schema.sql](specs/schema.sql) | SQLite 3 DDL | Executable DDL with WAL pragmas, 64-bit integer minor-unit columns, double-entry balance checks, `PRIVATE_QUARANTINE` defaults, and append-only audit triggers |
| **REST & Webhook API Spec** | [specs/openapi.yaml](specs/openapi.yaml) | OpenAPI 3.1.0 YAML | Complete HTTP REST & Webhook API specification under `/api/v1` (plus `/api/health` watchdog alias) |

### C. Project Index & Automated Verification Suite (`PROJECT.md`, `TEST_INFRA.md`, `tests/`)

| Artifact | Path | Purpose |
|---|---|---|
| **Project Index & Interface Contracts** | [PROJECT.md](PROJECT.md) | Master feature inventory (F01–F27), milestone ownership, and binding cross-module interface contracts |
| **Verification Methodology** | [TEST_INFRA.md](TEST_INFRA.md) | Opaque-box E2E verification strategy, execution commands, and tier pass criteria |
| **Pytest Shared Fixtures** | [tests/conftest.py](tests/conftest.py) | Shared parsers and fixtures for YAML, JSON Schema, SQLite DDL, OpenAPI, and Markdown link verification |
| **Tier 1: Deliverables & Schemas** | [tests/test_tier1_deliverables_and_schemas.py](tests/test_tier1_deliverables_and_schemas.py) | Deliverable presence, zero-placeholder checks, YAML/JSON Schema/SQLite/OpenAPI/AppArmor syntax validity |
| **Tier 2: Boundaries & Invariants** | [tests/test_tier2_boundaries_and_invariants.py](tests/test_tier2_boundaries_and_invariants.py) | Financial accounting invariants (int64 minor units, balanced journal, arrears separation, Hamilton rounding, occupancy proration), cross-source dedup, and dual-listener security boundaries |
| **Tier 3: Cross-Document Contracts** | [tests/test_tier3_cross_document_contracts.py](tests/test_tier3_cross_document_contracts.py) | Cross-document contract alignment (slug, ports, RBAC roles, 10 `sharehouse_*` events, MQTT topics, `SH_*` action IDs), terminology consistency, and relative Markdown link integrity |
| **Tier 4: E2E AU Share-House Scenarios** | [tests/test_tier4_end_to_end_scenarios.py](tests/test_tier4_end_to_end_scenarios.py) | Real-world Australian share-house lifecycle scenarios (move-in/out proration, Up Bank Osko & BPAY reconciliation, arrears guard, CDR consent expiry) and 100% F01–F27 feature traceability |
| **Tier 5: Adversarial & Competitive Hardening** | [tests/test_tier5_adversarial_and_competitive.py](tests/test_tier5_adversarial_and_competitive.py) | White-box adversarial SQLite/regex/timezone/RBAC hardening plus competitive-superiority verification (`itemized_lines`, FX, `recurring_schedules`, `.ics`, meals, assets, cashflow runway, rules, split-debit quarantine) |

---

## Key Architectural Decisions Summary

| Architectural Area | Canonical Decision | Key Engineering & Compliance Rationale |
|---|---|---|
| **HA 2026.2 App Packaging & Security Rating** | `arch: [aarch64, amd64]` only; single multi-arch `Dockerfile` (`FROM ghcr.io/home-assistant/base:3.24`); `init: false` (S6-Overlay v3); **no `build.yaml` or `codenotary`**; `app_config` mount; **8 / 8** Supervisor security rating (`5` base + `2` ingress + `1` custom `apparmor.txt`; `host_network: false`; no `hassio_role: manager/admin`). | Complies with HA 2025.12 32-bit drop, Supervisor 2026.04 `build.yaml` deprecation, and Supervisor 2026.03.2 LAN routing security advisory. |
| **Isolated Multi-Listener Auth & RBAC** | Strict **`:8099` Ingress** (`172.30.32.2` allowlist only, `panel_admin: false` enforced server-side since Supervisor 2026.10.2, fail-closed `X-Remote-User-Id`, admin lookup via Core WS `config/auth/list`) isolated from opt-in **`:8098` External Portal** (`ports: {"8098/tcp": null}` disabled by default, independent passkey/invite/magic-link sessions + optional `auth_api` using `X-Supervisor-Token`, NEVER trusting `X-Remote-User-*`) and container-internal **`:8097` HACS Companion** (`CoreIntegrationBearer`). Four RBAC roles: `admin`, `member`, `guest`, `former_tenant`. | Prevents Ingress spoofing, avoids OIDC username-keying bugs (`X-Remote-User-Name` can be absent and is never used for auth), supports non-HA housemates, and incurs zero security-rating penalty when `:8098` is unused. |
| **Backend & Frontend Runtime** | **Python 3.12+ (`FastAPI`, `SQLAlchemy 2.0 / SQLModel`, `Alembic`, `APScheduler`)** serving a compiled static **React 19 + TypeScript + Vite (`base: './'`) + Jupiter Design System (`belikh/design`)** SPA (safely escaped `X-Ingress-Path` injection; HA 2026.8 iframe safe-area `handleSafeArea: true`). | Targets **≤ 120 MB idle / ≤ 300 MB peak RAM** on Home Assistant Green (4 GB / 32 GB eMMC) and Raspberry Pi 4 (2–4 GB) with **0 MB extra Node runtime RAM**. |
| **Permissive PDF, Decryption & OCR Stack** | **`pdfplumber` (MIT) + `pikepdf` (MPL-2.0) + `pypdfium2` (Apache-2.0)** + `pyzbar`/`zxing-cpp` (EPC/Swiss QR) + serialised 1-thread **Tesseract 5** (`OMP_THREAD_LIMIT=1`, ≤ 300 DPI default) + optional **RapidOCR (ONNX)**. | Explicitly **excludes GNU AGPL-3.0 `PyMuPDF`** to preserve permissive MIT/Apache licensing, and excludes RAM-heavy `Docling` and `PaddleOCR` that trigger OOMs or segfaults on ARM64 Pi hardware. |
| **Australian Banking & Legal Compliance** | Free native **Up Bank API v1** (PAT, HMAC-SHA256 webhooks, polling fallback; **Up Essentials Saver** & **2Up PayID**) plus regulated 2026 **CDR Representative bridges** (**BankSync** A$10/mo, **Redbark** A$19/mo + SimpleFIN, **PocketSmith** A$14.95/mo). Tracks 12-month CDR Rule 4.14 renewals, includes zero-cost **OFX/QFX/CSV/PDF** imports, DKIM Westpac/NAB/St.George alert emails, Android/iOS mobile push hooks, and **fail-closed `PRIVATE_QUARANTINE`** on mixed accounts. | Enforces a **hard architectural ban on screen scraping** under **ASIC ePayments Code Clause 12.2** (which forfeits bank fraud protection when passwords are shared) while giving every Australian bank a zero-cost or regulated CDR path. |
| **Database, Vault & Backup Safety** | **SQLite (WAL mode)** at `/data/sharehouse.db` + **AES-256-GCM encrypted `/data/vault.db`** (never plaintext `options.json`) + `/data/attachments/` + `/share/sharehouse/bank_imports/`. Protected by **`backup: cold` (`timeout: 30`)** in v1.0 and optional **`backup: hot` + `backup_pre` `VACUUM INTO`** in v1.1. | Eliminates silent SQLite WAL corruption during native HA backups while keeping setup low-friction (with optional PostgreSQL DSN escape hatch via SQLAlchemy 2.0). |
| **Phased Hybrid HA Integration** | **Phase 1 (v1.0)**: Core REST/WS API (`person.*`, meters, `todo.*`, `calendar.*`, actionable push notifications, 10 custom `sharehouse_*` events) + optional **MQTT Discovery** (`services: ["mqtt:want"]`, Parent Device `sharehouse_hub` + Child Devices `sharehouse_resident_<id>`). **Phase 2 (v1.1/v2.0)**: optional HACS Companion Integration (`custom_components/sharehouse/`, `:8097` Bearer auth) for native `sensor`/`calendar`/`todo`/Assist/Energy Dashboard backfill (`async_add_external_statistics`). | **Explicitly rejects `POST /core/api/states/*`** (transient entities with no `unique_id`, wiped on HA restart), delivering immediate zero-HACS install value in v1.0 and full native entities in Phase 2. |

---

## Quick-Start Reading Guide by Role

| Stakeholder Role | Recommended Reading Path |
|---|---|
| **Head Tenant / Product Owner** | 1. [README.md](README.md) → 2. [docs/01-research-and-product-vision.md](docs/01-research-and-product-vision.md) (market gap & phased roadmap) → 3. [docs/02-user-personas-ux-and-governance.md](docs/02-user-personas-ux-and-governance.md) (anti-surveillance trust model & wireframes) → 4. [docs/07-australian-banking-and-reconciliation.md](docs/07-australian-banking-and-reconciliation.md) (dedicated Up Essentials Saver / 2Up setup & CDR options) → 5. [docs/09-implementation-roadmap-and-testing-plan.md](docs/09-implementation-roadmap-and-testing-plan.md). |
| **Backend / Home Assistant Engineer** | 1. [PROJECT.md](PROJECT.md) (Interface Contracts) → 2. [docs/03-ha-addon-platform-architecture.md](docs/03-ha-addon-platform-architecture.md) + [specs/config.yaml](specs/config.yaml) → 3. [docs/05-email-ingestion-and-bill-parsing.md](docs/05-email-ingestion-and-bill-parsing.md) + [specs/bill-extraction.schema.json](specs/bill-extraction.schema.json) → 4. [docs/06-financial-ledger-and-splitting-engine.md](docs/06-financial-ledger-and-splitting-engine.md) → 5. [docs/08-data-model-and-api-contracts.md](docs/08-data-model-and-api-contracts.md) + [specs/schema.sql](specs/schema.sql) + [specs/openapi.yaml](specs/openapi.yaml). |
| **Security & Privacy Reviewer** | 1. [docs/04-security-privacy-and-auth.md](docs/04-security-privacy-and-auth.md) + [specs/apparmor.txt](specs/apparmor.txt) → 2. [docs/02-user-personas-ux-and-governance.md](docs/02-user-personas-ux-and-governance.md) (Anti-Surveillance Trust Model & Dual-Listener Isolation) → 3. [docs/05-email-ingestion-and-bill-parsing.md](docs/05-email-ingestion-and-bill-parsing.md) (Local Reversible PII Redaction Gateway) → 4. [docs/07-australian-banking-and-reconciliation.md](docs/07-australian-banking-and-reconciliation.md) (ASIC ePayments Code Clause 12.2 & fail-closed `PRIVATE_QUARANTINE`). |
| **QA / Verification Engineer** | 1. [TEST_INFRA.md](TEST_INFRA.md) → 2. [PROJECT.md](PROJECT.md) (§ Interface Contracts & Feature Inventory F01–F27) → 3. [docs/09-implementation-roadmap-and-testing-plan.md](docs/09-implementation-roadmap-and-testing-plan.md) → 4. Execute `pytest tests/` across Tiers 1–5 ([tests/test_tier1_deliverables_and_schemas.py](tests/test_tier1_deliverables_and_schemas.py) through [tests/test_tier5_adversarial_and_competitive.py](tests/test_tier5_adversarial_and_competitive.py)). |

### Automated Verification Overview

This repository is backed by a 5-tier automated pytest verification suite (`137` tests across Tiers 1–5) in `tests/` (documented in [TEST_INFRA.md](TEST_INFRA.md) and [TEST_READY.md](TEST_READY.md)):
- **Tier 1 (`test_tier1_deliverables_and_schemas.py`, `43` tests)**: Verifies all 9 architecture docs, 8 machine-readable specs, zero placeholders, and clean parsing of YAML, JSON Schema Draft 2020-12, SQLite 3 DDL, OpenAPI 3.1.0, and AppArmor syntax.
- **Tier 2 (`test_tier2_boundaries_and_invariants.py`, `41` tests)**: Exercises accounting invariants (64-bit integer cents, double-entry balance enforcement, arrears separation, Hamilton rounding zero-bias convergence, occupancy proration), cross-source bank deduplication, and security boundaries.
- **Tier 3 (`test_tier3_cross_document_contracts.py`, `10` tests)**: Enforces cross-document alignment on canonical slug, ports (`:8099`/`:8098`), RBAC roles, all 10 `sharehouse_*` HA events, MQTT Discovery topics, `SH_*` actionable notification IDs, and relative Markdown link integrity.
- **Tier 4 (`test_tier4_end_to_end_scenarios.py`, `31` tests)**: Validates end-to-end Australian share-house lifecycle scenarios (move-in/out proration, Up Bank Osko/PayID & BPAY matching, carried-over arrears protection, CDR Rule 4.14 renewal) and 100% traceability across features F01–F26.
- **Tier 5 (`test_tier5_adversarial_and_competitive.py`, `12` tests)**: Exercises white-box adversarial SQLite triggers (`bills` immutability & `NO REPLACE`, `polls.ballot_type` lock, `reconciliation_links` re-quarantine, `bank_transaction_splits` conservation, `guest` default expiry, dynamic `ON DELETE CASCADE` FK indexes, domain `CHECK`s), Draft 2020-12 `allOf` invariants, linear-time regex safety, competitive-superiority OpenAPI parity, and `F27` / cross-document count consistency.

<p align="right"><sub>jupiter.au</sub></p>
