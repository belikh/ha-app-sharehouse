# ShareHouse Documentation

## First-Boot Setup

1. Start the **ShareHouse** app and open it from the Home Assistant sidebar (**ShareHouse**).
2. As the Home Assistant Owner or Admin, complete the onboarding wizard (`POST /api/v1/auth/bootstrap`) to create the household settings and link your admin resident profile.
3. Add housemates in **Residents** and generate single-use onboarding links (`POST /api/v1/auth/invites`). Unmapped Home Assistant users are never auto-provisioned.

## Secrets & Vault (`/data/vault.db`)

Never place passwords, OAuth tokens, Up Bank PATs, or API keys in the app configuration options. All credentials are stored in the AES-256-GCM encrypted `/data/vault.db`.

- **Key Mode 1 (default)**: Uses `/data/.master.key` (`0600`) for unattended Home Assistant OS restarts. Enable **Home Assistant Encrypted Backups** for off-host confidentiality.
- **Key Mode 2 (optional passphrase KEK)**: Wraps the vault DEK with an Argon2id passphrase and requires an admin Ingress unlock (`POST /api/v1/vault/unlock`) after restart.

## Configuration Options

- `log_level`: Logging verbosity (`trace`, `debug`, `info`, `notice`, `warning`, `error`, `fatal`).
- `default_currency`: Default ISO 4217 3-letter currency code (e.g., `AUD`).
- `timezone`: IANA timezone (e.g., `Australia/Sydney`) used for scheduling and local-date banking upgrades.
- `mqtt_discovery_enabled`: Enable optional MQTT Discovery (`services: ["mqtt:want"]`).
- `external_portal_enabled`: Enable the isolated `:8098` portal & webhook listener (also map `8098/tcp` behind a TLS reverse proxy or Cloudflare Tunnel).
- `max_upload_mb`: Maximum streaming upload cap in MiB (`5`–`50`, default `25`).
- `ocr_engine`: Stage 2 PDF OCR engine (`disabled`, `tesseract`, `rapidocr`). `rapidocr` automatically falls back on hosts under 4 GB RAM.
- `ocr_max_dpi`: Maximum rasterization DPI (`150`–`300`, capped at `200` on hosts with `<= 2.5 GB` RAM).
- `raw_artifact_retention`: Raw PDF/EML retention window (`0d`, `90d`, `1y`, `7y`).
- `bank_import_watch_enabled`: Watch `/share/sharehouse/bank_imports/` every 60 seconds for OFX/QFX/CSV/PDF statements.
