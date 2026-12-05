# ShareHouse E2E Verification Infrastructure & Test Methodology

> **Scope**: Opaque-Box & White-Box End-to-End Verification Track (Tiers 1–5) for the ShareHouse Home Assistant App (Add-on) planning, architecture, and specification deliverables in `/home/antigravity`.
> **Authoritative Requirements**: Derived strictly from `/home/antigravity/.agents/teamwork/ORIGINAL_REQUEST.md` and `/home/antigravity/PROJECT.md` (Interface Contracts #1–#6 and Feature Inventory F01–F27).

---

## 1. Test Philosophy & Opaque-Box Principles

1. **Strict Opaque-Box Specification Derivation**: Every assertion in `tests/` is derived exclusively from the user's original request and the global cross-module Interface Contracts in `PROJECT.md`, without inspecting or overfitting to Milestone M1–M5 drafts.
2. **Contract-Strict, Implementation-Resilient**:
   - **Uncompromising** on HA 2026 packaging rules (quoted string `version`, `aarch64`/`amd64` only, `panel_admin: false`, `backup: cold`, zero `build.yaml`/`codenotary`), security hardening (`apparmor.txt`, `172.30.32.2`, `X-Remote-User-Id`, fail-closed `PRIVATE_QUARANTINE`), integer minor-unit financial accounting (`*_cents`), append-only audit logs, immutable posted ledger entries, valid JSON Schema Draft 2020-12 / OpenAPI 3.1.0 / SQLite 3 WAL DDL, and zero prohibited recommendations (no AGPL `PyMuPDF`, no screen-scraping under ASIC ePayments Code Clause 12.2).
   - **Resilient** to legitimate M1–M5 authoring variations via normalized HA `map:` parsing (string or object syntax), JSON Schema `$ref`/`anyOf`/`oneOf` unwrapping, OpenAPI `servers[].url + path` normalization, and dynamic SQLite table/column introspection (`PRAGMA table_info`, `PRAGMA foreign_key_list`, `CHECK` enum extraction).
3. **Zero Silent Skips**: Missing workspace deliverables, invalid schemas, broken SQLite triggers, or missing cross-document contract tokens always **FAIL loudly** — `pytest.skip` is never used for absent deliverables.
4. **Dry-Run & Fault-Injection Isolation**: The entire unmodified test suite supports pointing at any isolated workspace directory via `--workspace-root=<dir>` (using `=` avoids `PytestCacheWarning` when run outside `/home/antigravity/tests`), `SHAREHOUSE_WORKSPACE=<dir>`, or `SHAREHOUSE_WORKSPACE_ROOT=<dir>` (defaulting to `/home/antigravity`). This enables golden synthetic workspace verification, empty-workspace (`0 passed, 0 skipped`) checks, and adversarial mutation testing inside `mktemp -d` without touching `/home/antigravity`.

---

## 2. Master Feature Inventory Traceability Matrix (F01–F27 Across Tiers 1–5)

| Feature | Summary | Milestone | Primary Deliverables | Tier 1 | Tier 2 | Tier 3 | Tier 4 |
|---|---|---|---|---|---|---|---|
| **F01** | Competitive & HA Ecosystem Gap Analysis | M1 | `docs/01-*`, `README.md` | Presence & size | Zero placeholders | Links & verified URLs | `F01` traceability |
| **F02** | Phased Share-House Feature Roadmap | M1 | `docs/01-*`, `README.md` | Presence & size | Zero placeholders | README index & links | `F02` traceability |
| **F03** | User Personas & Low-Tech Adoption Path | M1 | `docs/02-*` | Presence & size | Zero placeholders | `:8098` portal alignment | `F03` traceability |
| **F04** | Anti-Surveillance & Interpersonal Trust Model | M1 | `docs/02-*` | Presence & size | Zero placeholders | Quarantine & audit sync | Scenario 5 & `F04` |
| **F05** | Peer Chore Rotation, Consumables & Tenancy Ops | M1 | `docs/02-*`, `schema.sql`, `openapi.yaml` | DDL tables & API paths | `todo.*`-safe scan | Cross-doc ops sync | `F05` traceability |
| **F06** | UI/UX Information Architecture & Wireframes | M1 | `docs/02-*`, `docs/08-*` | Presence & size | Zero placeholders | Ingress & safe-area sync | `F06` traceability |
| **F07** | 2026 HA App Packaging & Manifest Spec | M2 | `docs/03-*`, `config.yaml`, `repository.yaml` | Exact manifest checks, no `build.yaml` | No 32-bit / `codenotary` | Contract #1 alignment | `F07` traceability |
| **F08** | Custom AppArmor Profile & Container Hardening | M2 | `docs/03-*`, `docs/04-*`, `apparmor.txt` | Balanced syntax, `/data`, `/share`, 8/8 checks | No `host_network` / `sys_admin` | Path & hardening sync | `F08` traceability |
| **F09** | Dual-Listener Auth & Multi-Resident RBAC | M2 | `docs/04-*`, `config.yaml`, `schema.sql`, `openapi.yaml` | `:8099`/`:8098`, dual `securitySchemes` | Invalid RBAC role DB rejection | `172.30.32.2`, `X-Remote-User-Id`, 4 roles | Scenario 2 & `F09` |
| **F10** | Phased Hybrid HA Ecosystem Integration | M2 | `docs/03-*`, `docs/08-*`, `config.yaml` | `mqtt:want`, `homeassistant_api` | Transient `/core/api/states` rejected | 10 HA events, MQTT topic, `SH_` actions | `F10` traceability |
| **F11** | Hardware Resource Budgets & SQLite Backup Safety | M2 | `docs/03-*`, `docs/09-*`, `config.yaml` | `backup: cold`, `timeout: 30`, WAL pragma | WAL file-backed execution | Contract #1 backup sync | Scenario 1 WAL & `F11` |
| **F12** | Encrypted Secret Vault, Audit Log & Threat Model | M2 | `docs/04-*`, `schema.sql`, `config.yaml` | Audit table, triggers & zero plaintext `options`/`schema` | Live audit self-assignment immutability | `/data/vault.db` cross-doc sync | Scenario 5 audit & `F12` |
| **F13** | Multi-Channel Email Ingestion Architecture | M3 | `docs/05-*`, `schema.sql`, `openapi.yaml` | Email tables & API routes | Non-PK email dedup `UNIQUE` index | `/data/attachments` sync | `F13` traceability |
| **F14** | 4-Stage Cascading Bill Parsing Pipeline | M3 | `docs/05-*`, `vendor-template-example.yaml` | YAML parse & recursive regex `re.compile()` | All-doc AGPL `PyMuPDF` exclusion check | `extraction_tier` alignment | `F14` traceability |
| **F15** | Australian Utility & Regional Bill Schema | M3 | `docs/05-*`, `bill-extraction.schema.json` | Draft 2020-12 + 4 valid AU/EU payloads | Float/negative tax/enum rejection; GST=0 | Contract #2 cross-doc sync | Scenarios 1–3 & `F15` |
| **F16** | Local Reversible PII Redaction Gateway | M3 | `docs/04-*`, `docs/05-*` | Presence & size | Zero placeholders | Verified URLs & cross-links | `F16` traceability |
| **F17** | Double-Entry Ledger & Arrears Anti-Double-Counting | M3 | `docs/06-*`, `schema.sql` | `journal_entries`/`ledger_lines`, int64 cents | Arrears identity, posted immutability & DB-level `SUM(debit)==SUM(credit)` trigger | Contract #4 alignment | Scenarios 1 & 3 & `F17` |
| **F18** | Occupancy Proration, Hamilton Rounding & Settlements | M3 | `docs/06-*`, `schema.sql` | Cent-debt & occupancy tables | Deliverable-bound Hamilton 12-mo 0-bias & 3 vacancy policies (`docs/06` + `schema.sql`) | Vacancy & cent-debt sync | Scenarios 1–2 & `F18` |
| **F19** | Exhaustive Australian Bank API & Aggregator Matrix | M4 | `docs/07-*` | Presence & size | Excluded aggregators absent from schema | Verified URLs & citations | `F19` traceability |
| **F20** | Australian CDR Regulatory & Personal-Use Bridges | M4 | `docs/07-*` | CDR adapters in bank schema | CDR adapter enum validation | `sharehouse_cdr_consent_expiring` sync | Scenario 5 & `F20` |
| **F21** | Native Up Bank API v1 & Dedicated House Account | M4 | `docs/07-*`, `bank-transaction-event.schema.json`, `openapi.yaml` | Up API payloads & webhook routes | `HELD`→`SETTLED` validation | Contract #3 adapter sync | Scenario 1 & `F21` |
| **F22** | Zero-Cost AU Non-API Ingestion & ePayments Code Ban | M4 | `docs/07-*`, `bank-transaction-event.schema.json` | CSV/OFX/email/mobile payloads | ASIC ePayments Code 12.2 ban; deliverable-bound running-balance dedup | `/share/sharehouse/bank_imports` sync | Scenario 4 & `F22` |
| **F23** | Unified `BankTransactionEvent` Bus & Payment Matching | M4 | `docs/07-*`, `bank-transaction-event.schema.json`, `schema.sql` | Draft 2020-12 + 5 channel payloads + `default: PRIVATE_QUARANTINE` | Deliverable-bound `±3d` upgrade, 280-char memo, `PRIVATE_QUARANTINE` | Contract #3 cross-doc sync | Scenarios 4–5 & `F23` |
| **F24** | Canonical SQLite DDL & Data Model Specification | M5 | `docs/08-*`, `schema.sql` | Clean SQLite exec, WAL, FK, all tables, int64 | FK, CHECK, UNIQUE, immutability & DB balance triggers | Contract #4 DDL sync | Scenarios 1–5 & `F24` |
| **F25** | OpenAPI 3.1 REST, Webhook, MQTT & HA Event Contracts | M5 | `docs/08-*`, `openapi.yaml` | OpenAPI 3.1.0, `$ref` resolution, all domains, dual auth, health & int64 `*_cents` | Zero placeholders | Contract #1/#5 alignment | `F25` traceability |
| **F26** | Phased Implementation Roadmap, Risk Register & Verification Plan | M5 | `docs/09-*` | Presence & size | Meta-lint-safe placeholder scan | Cross-doc links | `F26` traceability |
| **F27** | Automated E2E Verification (Tiers 1–4) + Tier 5 Hardening | M6 / E2E | `TEST_INFRA.md`, `TEST_READY.md`, `tests/*` | Tier 1 gate | Tier 2 gate | Tier 3 gate | Tier 4 gate + Tier 5 |

---

## 3. Test Architecture & Zero-Install Runtime Dependency Bridge

### 3.1 Suite Layout

| File | Pytest Marker | Test Count | Responsibility |
|---|---|---|---|
| `tests/conftest.py` | *(shared)* | — | Workspace root resolution, zero-install YAML & JSON Schema Draft 2020-12 bridges, internal & workspace-contained relative `$ref` schema type resolution, OpenAPI server-variable dual expansion, SQLite introspection, pre-seeded CoA / composite / `WITHOUT ROWID` / `SETTLED`-aware ledger & row-builder harness, CommonMark link & strict placeholder scanners (incl. whitespace-tolerant CI grep anti-smuggling), exact integer/Fraction reference engines. |
| `tests/test_tier1_deliverables_and_schemas.py` | `-m tier1` | `43` | Deliverable existence/size, guarded `build.yaml` absence, HA 2026 `config.yaml` (strict ports, explicit `apparmor: true`, `host_pid`/`host_ipc`/`host_dbus`/`kernel_modules` hardening, camelCase/alias/`password(...)` secret scanning with non-secret metadata exemptions), `repository.yaml`, `apparmor.txt` (rule-level parser accepting `/data{/,/**}` and blocking `complain`/`unconfined` flags, bare `file,`/`capability,`, same-line multi-rules, quoted/append root wildcards & execute transitions with targets), `vendor-template-example.yaml` recursive + `fields`/`extractors` regex compilation, Draft 2020-12 JSON Schemas (strict non-nullable integer bill monetary fields, strict integer `amount_cents` & `running_balance_cents`) + canonical valid payloads, SQLite WAL/FK/table/trigger execution, OpenAPI 3.1.0 structural, internal & relative-file (`is_file()`) `$ref` resolution, per-scheme dual auth (explicitly banning `X-Remote-User-Name` schemes) & strictly-integer `*_cents` across components/paths/webhooks/`pathItems`/relative `$ref`s. |
| `tests/test_tier2_boundaries_and_invariants.py` | `-m tier2` | `41` | Invalid & boundary JSON Schema payloads (incl. float/string/null bill monetary fields & float `running_balance_cents`), empirical SQLite constraint enforcement (RBAC CHECK, FK, self-assignment audit & posted ledger immutability on `journal_entries` & `ledger_lines` including `BEFORE/AFTER INSERT` blocking appends to posted entries, 1-line & 2-line unbalanced DB-level `SUM(debit_cents) == SUM(credit_cents)` posting trigger, singleton `vacancy_policy` `UPDATE` checks, `dedup_hash` UNIQUE, fail-closed `PRIVATE_QUARANTINE`, positive `amount_cents`, non-PK email dedup UNIQUE), deliverable-bound financial/Hamilton/proration/dedup invariants (`0` empty-workspace passes), strict zero-placeholder scan, prohibited recommendation enforcement (subject-local clause-scoped all-doc `PyMuPDF` exclusion, ASIC 12.2 screen-scraping ban/anti-endorsement, and all-doc `POST /core/api/states` check with read-only `GET`/`curl`/`.get()` exemptions). |
| `tests/test_tier3_cross_document_contracts.py` | `-m tier3` | `10` | Relative Markdown link resolution (CommonMark fenced/inline-code/HTML-comment/GFM-footnote safe; rejects absolute & `file://` URIs), `README.md` master index coverage, cross-document token alignment for Interface Contracts #1–#6 (incl. clause-scoped anti-negation `docs/03` `backup: cold`, subject-local clause-scoped cross-doc `X-Remote-User-Name` prohibition with STRIDE/consequence support, `/data{/,/**}` AppArmor path check, curly/angle MQTT topic & Android 3-action limit checks), and verified non-placeholder `https://` research citations across `docs/01-*`–`docs/07-*`. |
| `tests/test_tier4_end_to_end_scenarios.py` | `-m tier4` | `31` | 6 realistic Australian share-house end-to-end scenarios exercising `specs/schema.sql`, JSON Schemas, and exact financial engines (`125` opaque-box Tiers 1–4 tests), plus parametrized `F01`–`F26` feature traceability checks. |
| `tests/test_tier5_adversarial_and_competitive.py` | `-m tier5` | `12` | White-box adversarial hardening (`bills` backward-status/anti-replace/16-column immutability & `REJECTED` lifecycle, `poll_votes`/`polls.ballot_type` triggers, `bank_accounts` downgrade & `reconciliation_links` reversal/delete re-quarantine, `bank_transaction_splits` authority/conservation triggers, `guest` default-expiry triggers, dynamic `ON DELETE CASCADE` FK index & domain `CHECK`s, `client_idempotency_keys`, AEST/AEDT local-date `±3d`, NBSP + multi-space negation regexes, Draft 2020-12 `allOf` invariants `I1`–`I8`/`payment_refs`/`subset_split`, 0-occupant & leap-day proration) + competitive-superiority verification (`itemized_lines`, FX, `recurring_schedules`, `.ics`, meals, assets, attachments, cashflow runway, rules, `F27` & cross-doc count consistency — `137` total suite tests). |

### 3.2 Zero-Install Runtime Dependency Resolution

`/opt/pipx/bin/pytest` runs Python 3.12 with stdlib `sqlite3` (`3.45.1`) inside an isolated pipx venv without `pyyaml` or `jsonschema`. Rather than mutating the host environment or installing packages, `tests/conftest.py` provides a transparent **native-first + pre-installed-interpreter bridge**:

```text
YAML Parsing (load_yaml):
  1. Native `import yaml` (fast path if installed in active venv)
  2. Fallback 1 -> `/usr/bin/python3` (PyYAML 6.0.1) — preserves exact scalar types
                   (int/float/str/bool/None) so unquoted `version: 1.0` fails as float
  3. Fallback 2 -> `/opt/pipx/venvs/check-jsonschema/bin/python` (ruamel.yaml)

JSON Schema Draft 2020-12 (check_meta_schema_2020_12 / validate_json_schema_batch):
  1. Native `import jsonschema` (Draft202012Validator + strict FormatChecker)
  2. Fallback   -> `/opt/pipx/venvs/check-jsonschema/bin/python` (jsonschema 4.26.0)
                   ALWAYS augmented with strict RFC 3339 `date-time` checker requiring
                   both 'T'/'t' separator and explicit timezone offset (`tzinfo is not None`),
                   plus strict `date` (YYYY-MM-DD) and `uuid` checkers.

SQLite 3 Execution:
  - Native Python 3.12 stdlib `sqlite3` (`:memory:` + file-backed `tmp_path` WAL DB).
```

---

## 4. Real-World Tier 4 Australian Share-House Scenarios

1. **Scenario 1 — Origin Energy Arrears + Up Bank `HELD`→`SETTLED` + 3-Month Hamilton Rotation**: Validates a Q1 Origin Energy bill with `$150.00` previous balance, `$50.00` partial payment, `$100.00` new charges (`$9.09` GST, `$200.00` total due) — proving only `$100.00` is split (no arrears double-counting), verifying 3-month Hamilton cent-debt rotation achieves exact `$100.00` per resident with `0` drift, validating Up Bank `HELD`→`SETTLED` BPAY idempotency, and persisting balanced double-entry postings in SQLite WAL.
2. **Scenario 2 — Sydney Water GST-Free + 90-Day Occupancy Proration + Move-Out Settlement**: Validates a `$270.00` GST-free (`tax_cents: 0`) Sydney Water bill across a 90-day period with mid-cycle move-out, 30-day room vacancy, and new move-in across all 3 Contract #4 vacancy policies (`absorb_by_active`, `charge_house_fund`, `charge_landlord`) plus prime-cent (`$270.01`) conservation and `former_tenant` final bond settlement to exact `$0.00` net balance.
3. **Scenario 3 — Solar Feed-In Credit Note & Amended Utility Invoice Reversing Entries**: Validates a `-$45.00` solar feed-in credit note, verifies SQLite posted `journal_entries` and `ledger_lines` reject `UPDATE` and `DELETE`, and posts a complete 4-entry audit trail (estimated bill → reversal → amended actual bill → solar credit) converging to exact net `$111.00` (`$37.00`/housemate).
4. **Scenario 4 — CommBank CSV Same-Day Rent Collision & Lump-Sum Osko Overpayment**: Proves two identical `$250.00` same-day CommBank CSV rows with different `running_balance_cents` generate distinct SHA-256 `dedup_hash` values (both persisted), re-importing Row 1 is rejected via `UNIQUE(dedup_hash)`, and a `$350.00` lump-sum Osko transfer clears `$313.34` in open items while booking `$36.66` to prepayment credit liability.
5. **Scenario 5 — Spoofed PayID Quarantine, DKIM→BankSync CDR `±3d` Upgrade, Private Coffee & Audit Log**: Verifies spoofed `unverified_quarantine` emails never auto-upgrade, DKIM-verified Westpac alerts upgrade cleanly into settled BankSync CDR transactions within `±3d` (while next week's `+7d` rent stays separate), personal coffee debits fail closed into `PRIVATE_QUARANTINE` (0 rows exposed to `SHARED_HOUSE` queries), and the SQLite audit log rejects `UPDATE` and `DELETE`.
6. **Scenario 6 — Full Feature Inventory Traceability (`F01`–`F26`)**: Parametrized across all 26 product features in `PROJECT.md`, verifying substantive file coverage and every required concept group across its assigned docs and specs.

---

## 5. Coverage Thresholds & Acceptance Gates

| Metric | Required Threshold |
|---|---|
| Required Deliverable Presence (`README.md`, `docs/01`–`09`, 8 `specs/*`) | `18 / 18` (`100%`) |
| Feature Inventory Traceability (`F01`–`F27`) | `27 / 27` (`100%`) |
| Sequential Tier Gate (Tier 1 → Tier 2 → Tier 3 → Tier 4 → Tier 5) | `100%` PASS (`137/137`: `0` failed, `0` skipped, `0` errors) |
| YAML / JSON Schema Draft 2020-12 / SQLite DDL / OpenAPI 3.1.0 Parse Errors | `0` |
| Broken Internal OpenAPI `$ref`s or Relative Markdown Links | `0` |
| Unresolved Placeholder Markers or Prohibited Recommendations | `0` |

---

## 6. Execution & Synthetic Dry-Run Commands

### Run Against `/home/antigravity` (Sequential Gate)
```bash
pytest -v -m tier1 /home/antigravity/tests
pytest -v -m tier2 /home/antigravity/tests
pytest -v -m tier3 /home/antigravity/tests
pytest -v -m tier4 /home/antigravity/tests
pytest -v -m tier5 /home/antigravity/tests
```

### Run Complete Suite (All 5 Tiers — 137 Tests)
```bash
pytest -v /home/antigravity/tests
```

### Run Against an Isolated Synthetic Workspace (`mktemp -d`)
```bash
# Via environment variable (works from any CWD, including /tmp)
SHAREHOUSE_WORKSPACE="/tmp/synth_workspace" pytest -v /home/antigravity/tests

# Or via explicit CLI option (highest priority)
pytest -v --workspace-root="/tmp/synth_workspace" /home/antigravity/tests
```
