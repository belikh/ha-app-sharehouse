# Test Suite Ready — ShareHouse Home Assistant App E2E Verification Suite

- **Status**: `READY` (E2E Tiers 1–4 + Milestone M6 Tier 5 Adversarial & Competitive-Superiority Hardening Complete — `137/137` Automated Tests Passing)
- **Verification Infrastructure Guide**: `/home/antigravity/TEST_INFRA.md`
- **Test Suite Directory**: `/home/antigravity/tests/`
- **Total Collected Automated Tests**: `137` (zero skips, zero xfails, zero warnings under `-W error`)

---

## Test Runner

```bash
pytest /home/antigravity/tests/
```

- **Expected Exit Code**: `0` (when all 18 planning, architecture, and specification deliverables in `/home/antigravity` satisfy Interface Contracts `#1`–`#6` and Feature Inventory `F01`–`F27`)
- **Optional Flags**:
  - Strict warning check: `pytest -W error /home/antigravity/tests/`
  - Run by tier marker: `pytest -m tier1 /home/antigravity/tests/` (supports `tier1`, `tier2`, `tier3`, `tier4`, `tier5`)
  - Override target workspace root (for isolated verification): `pytest --workspace-root=/path/to/workspace /home/antigravity/tests/` or `SHAREHOUSE_WORKSPACE=/path/to/workspace pytest /home/antigravity/tests/`

---

## Coverage Summary

| Tier | Test Module | Pytest Marker | Collected Tests | Verification Scope |
|---|---|---|---:|---|
| **Tier 1** | `tests/test_tier1_deliverables_and_schemas.py` | `tier1` | 43 | All 18 required deliverables present & non-empty; `config.yaml` Contract #1 (`aarch64`/`amd64`, `8099`/`8098`, `apparmor: true`, `backup: cold`, `timeout: 30`, `mqtt:want`, `app_config`, 8/8 security hardening, zero plaintext secrets); `repository.yaml`; `apparmor.txt` syntax & least-privilege confinement; `vendor-template-example.yaml`; Draft 2020-12 JSON Schemas (`bill-extraction.schema.json`, `bank-transaction-event.schema.json`); executable SQLite 3 `schema.sql` (WAL, FKs, integer minor units, append-only triggers); OpenAPI 3.1.0 `openapi.yaml` (`paths`, `components`, strict integer `*_cents`, dual auth). |
| **Tier 2** | `tests/test_tier2_boundaries_and_invariants.py` | `tier2` | 41 | Draft 2020-12 invalid/boundary schema rejections & arrears accounting identity; live SQLite DB constraint enforcement (RBAC roles, FK integrity, append-only audit log & immutable posted ledger entries/lines across `BEFORE`/`AFTER INSERT`, DB-level `SUM(debit_cents) == SUM(credit_cents)` balance trigger, singleton vacancy policy); Hamilton largest-remainder zero-bias & occupancy proration invariants; cross-source bank dedup (`±3d`) & running-balance collision protection; zero placeholder text across all 18 deliverables; zero prohibited recommendations (ASIC ePayments Code Clause 12.2 screen-scraping ban, AGPL-3.0 `PyMuPDF` exclusion, transient `POST /core/api/states/*` rejection with read-only `GET` exemption). |
| **Tier 3** | `tests/test_tier3_cross_document_contracts.py` | `tier3` | 10 | Relative Markdown link resolution across `README.md` and `docs/01`–`09`; Interface Contracts `#1`–`#5` cross-document consistency (`8099`/`8098`, `172.30.32.2`, `X-Remote-User-Id`, cross-doc `X-Remote-User-Name` non-auth enforcement, `panel_admin: false`, non-negated `backup: cold`, `/data/sharehouse.db`, `/data/vault.db`, `/data/attachments/`, `/share/sharehouse/bank_imports/`, 4 RBAC roles, `/api/v1` + `/api/health`, 10 `sharehouse_*` HA events, MQTT Discovery topic/device hierarchy, `SH_` action IDs, `context.user_id`, Android 3-action limit, `ExtractedBill` & `BankTransactionEvent` contract alignment); verified `https://` citations across `docs/01`–`07`. |
| **Tier 4** | `tests/test_tier4_end_to_end_scenarios.py` | `tier4` | 31 | 5 end-to-end Australian share-house lifecycle scenarios (monthly AU electricity bill with arrears + GST + Up Bank webhook reconciliation; GST-free water bill with mid-cycle move-in/move-out occupancy proration + Hamilton rotating cent-debt tie-breaker; amended bill reversal + credit note + move-out final settlement; CommBank CSV-only same-day duplicate & running-balance disambiguation + mobile push `±3d` authoritative upgrade; fail-closed Mixed-Account Privacy Quarantine & RBAC access isolation) + 26 parametrized Feature Inventory Traceability checks (`F01`–`F26`). |
| **Tier 5** | `tests/test_tier5_adversarial_and_competitive.py` | `tier5` | 12 | White-box adversarial hardening (`bills` post-approval backward-status/anti-replace/16-column immutability & `REJECTED` lifecycle, `poll_votes`/`polls.ballot_type` triggers, `bank_accounts` downgrade & `reconciliation_links` reversal/delete re-quarantine, `bank_transaction_splits` authority/conservation triggers, `guest` default-expiry triggers, dynamic `ON DELETE CASCADE` FK index & domain `CHECK`s, `client_idempotency_keys`, AEST/AEDT local-date `±3d` boundary, NBSP + multi-space negation regexes, Draft 2020-12 `allOf` invariants `I1`–`I8`/`payment_refs`/`subset_split`, 0-occupant & leap-day proration) + competitive-superiority OpenAPI/docs parity (`itemized_lines`, FX, `recurring_schedules`, `.ics`, meals, assets, attachments, cashflow runway, rules, offline `Idempotency-Key`, `F27` & cross-doc counts). |
| **Total** | `tests/conftest.py` + 5 Tier Modules | `tier1`–`tier5` | **137** | Complete opaque-box & white-box verification of `ORIGINAL_REQUEST.md` and `PROJECT.md` Interface Contracts `#1`–`#6` & Features `F01`–`F27`. |

---

## Feature Checklist

Every feature in `PROJECT.md` (`F01`–`F27`) is verified by automated tests across Tiers 1–5 (`137/137` passing):

- [x] **F01** — Competitive & HA Ecosystem Gap Analysis (Tiers 1, 2, 3, 4)
- [x] **F02** — Phased Share-House Feature Roadmap (Tiers 1, 2, 3, 4)
- [x] **F03** — User Personas & Low-Tech Adoption Path (Tiers 1, 2, 3, 4)
- [x] **F04** — Anti-Surveillance & Interpersonal Trust Model (Tiers 1, 2, 3, 4)
- [x] **F05** — Peer Chore Rotation, Consumables & Tenancy Ops (Tiers 1, 2, 3, 4)
- [x] **F06** — UI/UX Information Architecture & Wireframes (Tiers 1, 2, 3, 4)
- [x] **F07** — 2026 HA App Packaging & Manifest Spec (Tiers 1, 2, 3, 4)
- [x] **F08** — Custom AppArmor Profile & Container Hardening (Tiers 1, 2, 3, 4)
- [x] **F09** — Dual-Listener Auth & Multi-Resident RBAC (Tiers 1, 2, 3, 4)
- [x] **F10** — Phased Hybrid HA Ecosystem Integration (Tiers 1, 2, 3, 4)
- [x] **F11** — Hardware Resource Budgets & SQLite Backup Safety (Tiers 1, 2, 3, 4)
- [x] **F12** — Encrypted Secret Vault, Audit Log & Threat Model (Tiers 1, 2, 3, 4)
- [x] **F13** — Multi-Channel Email Ingestion Architecture (Tiers 1, 2, 3, 4)
- [x] **F14** — 4-Stage Cascading Bill Parsing Pipeline (Tiers 1, 2, 3, 4)
- [x] **F15** — Australian Utility & Regional Bill Schema (Tiers 1, 2, 3, 4)
- [x] **F16** — Local Reversible PII Redaction Gateway (Tiers 1, 2, 3, 4)
- [x] **F17** — Double-Entry Ledger & Arrears Anti-Double-Counting (Tiers 1, 2, 3, 4)
- [x] **F18** — Occupancy Proration, Hamilton Rounding & Settlements (Tiers 1, 2, 3, 4)
- [x] **F19** — Exhaustive Australian Bank API & Aggregator Matrix (Tiers 1, 2, 3, 4)
- [x] **F20** — Australian CDR Regulatory & Personal-Use Bridge Analysis (Tiers 1, 2, 3, 4)
- [x] **F21** — Native Up Bank API v1 & Dedicated House Account Design (Tiers 1, 2, 3, 4)
- [x] **F22** — Zero-Cost AU Non-API Ingestion & ePayments Code Ban (Tiers 1, 2, 3, 4)
- [x] **F23** — Unified `BankTransactionEvent` Bus & AU Payment Rail Matching (Tiers 1, 2, 3, 4)
- [x] **F24** — Canonical SQLite DDL & Data Model Specification (Tiers 1, 2, 3, 4)
- [x] **F25** — OpenAPI 3.1 REST, Webhook, MQTT & HA Event Contracts (Tiers 1, 2, 3, 4)
- [x] **F26** — Phased Implementation Roadmap, Risk Register & Verification Plan (Tiers 1, 2, 3, 4)
- [x] **F27** — Automated E2E Acceptance & Consistency Verification Suite (Tiers 1–4 `125/125`) + Tier 5 Adversarial & Competitive-Superiority Hardening (`12/12` — **137/137 PASS**)
