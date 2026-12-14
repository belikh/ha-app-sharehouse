# Changelog

## 1.2.0

- Add per-person Home Assistant power-metered device attribution (`resident_power_meters` table, idempotent Alembic migration `0002_resident_power_meters`, upgrade-safe `DatabaseManager.bootstrap_schema()`, and SQLAlchemy 2.0 `autobegin` commit fix in `src/sharehouse/db/migrations/env.py`).
- Support multiple energy (`Wh`/`kWh`/`MWh`/`MJ`/`GJ`) and power (`W`/`kW`/`MW`) sensors per resident with shared-device percentage attribution splits (`<= 100%` per active entity), reboot-resilient cumulative `sum` deltas with positive `change` fallback, hourly power `mean` integration, largest-remainder Wh conservation, and automatic deactivation on resident offboarding.
- Add read-only live Home Assistant sensor discovery (`GET /api/v1/ha/power-meters` via `GET /core/api/states`), RBAC-enforced power-meter management (`GET/POST /api/v1/power-meters`, `PATCH/DELETE /api/v1/power-meters/{meter_id}`), and enriched active-sensor reporting in `GET /api/v1/privacy/sensors` (while keeping `PATCH /api/v1/privacy/me` strictly self-only).
- Wire Home Assistant Recorder hourly telemetry directly into bill split previews and approvals (`POST /api/v1/bills/{bill_id}/split-preview` and `approve`) in the house timezone with coverage and gap guardrails, explicit deduplication across `resident_power_meters`, opt-in privacy sensors, and room sub-meter day-overlap fallback, plus detailed per-resident `submeter_breakdown` responses.
- Add Settings, Privacy, and Bills UI flows for discovering and assigning Home Assistant power/energy sensors, reviewing transparency sensor attributions, and inspecting metered kWh splits and telemetry guardrail flags during bill review (backed by 20 Vitest tests).

## 1.1.0

- Complete the remaining 10 interactive OpenAPI flows in the frontend UI (bringing production coverage to 132/144 paths): Condition Reports & Inspection Checklists with inline attachment uploads/viewer, `.ics` calendar subscription listing and revocation, inline room and vendor profile editing, and promoted shared transaction split inspection, backed by 17 Vitest flow tests.
- Add the Phase 2 Home Assistant HACS Companion Integration (`custom_components/sharehouse/` and `hacs.json`) communicating strictly via `Authorization: Bearer` on `:8097` (summary and per-resident sensors, calendar, supplies to-do list, RBAC-scoped Assist intents, and `sharehouse.import_energy_backfill` recorder statistics service).
- Add Standalone Docker Compose mode (`docker-compose.standalone.yml`, `.env.standalone.example`, `STANDALONE_MODE=true` with `HA_URL` + `HA_LONG_LIVED_TOKEN` fallback), SQLite cold/hot backup and restore drills, and the HA Green / Raspberry Pi 4 soak benchmark script (`scripts/soak_benchmark.py`).
- Add ShareHouse Home Assistant App Store branding artwork (`sharehouse/icon.png` and `sharehouse/logo.png`) and refresh shipped documentation (`README.md`, `sharehouse/README.md`, `sharehouse/DOCS.md`).
- Fix `LogScrubberFilter` so structured `record.args` tuples and mappings (including `uvicorn.logging.AccessFormatter` 5-tuples on `/api/health` watchdog checks) format cleanly without `ValueError` while still redacting all secrets.
- Render PDF OCR pages directly in 8-bit greyscale and close PDFium/Pillow page buffers deterministically before invoking Tesseract, cutting 300 DPI OCR peak RSS by ~74 MB on constrained 512 MB hosts.
- Upgrade `vitest` to `^5.1.2` (resolving all open `@vitest/mocker` and `tinypool` Dependabot security alerts) and extend CI Ruff checks to `custom_components/` and `scripts/`.

## 1.0.4

- Expand frontend UI coverage to 122/144 OpenAPI paths (dispute resolution, OCR remaining pages, bank webhook test and auto-triage rules CRUD/dry-run/apply, kitty contributions, ledger journal entries/reversals, financial exports, calendar/notice/poll/asset/rules-history actions, resident offboarding/onboarding-pack/session revocation, Microsoft Graph device code flow, and `.sharc` archive import) with Vitest flow tests.
- Migrate frontend design tokens and light/dark themes to the Jupiter Design System (`belikh/design` latest release) and remove Fallout/Pip-Boy themes and CRT overlays.

## 1.0.3

- Switch Gmail setup in the Onboarding Wizard and Settings to Google OAuth 2.0 (Authorization Code + PKCE S256) with `gmail.readonly` scope, loopback redirect URL/code exchange, encrypted `/data/vault.db` credential storage, and 7-day Testing-mode expiry guardrails.

## 1.0.2

- Fix AppArmor `/init rix,` rule (plus S6-Overlay v3 `/run/` write, `/usr/lib/bashio/** rix`, `/share/` directory traversal, and `*_sharehouse` signal peer) so Home Assistant Supervisor can launch `/bin/sh /init` cleanly in enforce mode.
- Add live kernel AppArmor enforce-mode verification (`d49a5b82_sharehouse`) to the container CI smoke test.

## 1.0.1

- Build multi-arch `frontend-builder` stage natively on `$BUILDPLATFORM` to eliminate QEMU `linux/arm64` emulation hangs during container builds.

## 1.0.0

- Initial release of the ShareHouse Home Assistant App.
- Double-entry 64-bit integer minor-unit ledger (`1010`–`5190`), occupancy proration, Hamilton rounding, and move-out settlement PDFs.
- Multi-channel email ingestion and 4-stage cascading bill parser with fail-closed local reversible PII redaction gateway.
- Provider-agnostic Australian `BankTransactionEvent` bus with Up Bank API v1, OFX/QFX/CSV/PDF imports, DKIM bank alerts, and `PRIVATE_QUARANTINE`.
- Dual-listener isolation (`:8099` HA Ingress + opt-in `:8098` External Portal + Phase 2 `:8097` HACS Companion), 4-role RBAC, AES-256-GCM `/data/vault.db`, and hash-chained `audit_events`.
