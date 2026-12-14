# ShareHouse Home Assistant App

Local-first share house management for Home Assistant: automated email bill parsing, double-entry expense splitting, Australian banking reconciliation, and peer household operations.

## Highlights

- **8/8 Home Assistant Security Rating**: Ingress-first (`panel_admin: false`, `:8099`), custom enforced AppArmor confinement, S6-Overlay v3 non-root runtime (`sharehouse:sharehouse`), and AES-256-GCM encrypted `/data/vault.db`.
- **Automated Email Bills & Gmail OAuth 2.0 PKCE**: Dedicated IMAP/TLS mailbox, Microsoft Graph Device Code, Cloudflare Email Workers, and read-only BYO-GCP Gmail OAuth 2.0 (PKCE S256) with 4-stage PDF/QR/OCR extraction and human-in-the-loop review.
- **64-Bit Integer Double-Entry Ledger**: Zero floating-point currency maths (`*_cents`), carried-over arrears protection, occupancy proration, Hamilton largest-remainder rounding, and move-out final settlement PDFs.
- **Australian Banking & Privacy Quarantine**: Native Up Bank API v1, regulated CDR Representative bridges, zero-cost OFX/QFX/CSV/PDF imports, DKIM-verified alerts, local Australian timezone date matching (`Australia/Brisbane` / `Australia/Sydney`), and fail-closed `PRIVATE_QUARANTINE` on mixed accounts.
- **Peer Household Ops & Tenancy Governance**: Rotating chores, shared consumables synced with `todo.*`, condition reports and inspection checklists with photo attachments, versioned house rules, polls, shared calendar, and low-tech email digests.
- **Phase 2 HACS Companion & Standalone Docker Mode**: Optional HACS integration (`:8097` Bearer auth) for native `sensor`/`calendar`/`todo` entities, Assist intents, and Energy Dashboard backfill, plus `docker-compose.standalone.yml` (`STANDALONE_MODE=true`) for Docker hosts without Supervisor.

## Documentation

Open the **Documentation** tab (`sharehouse/DOCS.md`) for first-boot setup, Australian timezone configuration, Gmail OAuth 2.0 PKCE instructions, Condition Reports & Inspection Checklists, Phase 2 HACS Companion setup (`:8097`), and Standalone Docker Compose deployment.
