# Changelog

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
