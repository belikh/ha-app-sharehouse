# ShareHouse Documentation

## First-Boot Setup

1. Install **ShareHouse** (`ghcr.io/belikh/sharehouse`, multi-arch `aarch64` / `amd64`) from the Home Assistant App Store.
2. In the app **Configuration** tab, set `timezone` to your local Australian IANA timezone (for example `Australia/Brisbane` or `Australia/Sydney`) and save.
3. Start the **ShareHouse** app and open **ShareHouse** from the Home Assistant sidebar.
4. As the Home Assistant Owner or Admin, complete the onboarding wizard (`POST /api/v1/auth/bootstrap`) to initialise household settings and link your admin resident profile.
5. Add housemates in **Residents** and generate single-use onboarding invite links (`POST /api/v1/auth/invites`). Unmapped Home Assistant users are never auto-provisioned.

## Configuration Options

| Option | Type / Values | Default | Description |
|---|---|---|---|
| `log_level` | `trace`, `debug`, `info`, `notice`, `warning`, `error`, `fatal` | `info` | Runtime logging verbosity. |
| `default_currency` | 3-letter ISO 4217 code | `AUD` | Household ledger currency. |
| `timezone` | IANA timezone string | `Australia/Sydney` | Local timezone (for example `Australia/Brisbane` or `Australia/Sydney`) used for log timestamps, scheduled jobs, and `±3 day` local-date banking reconciliation upgrades. |
| `mqtt_discovery_enabled` | boolean | `true` | Enables optional MQTT Discovery (`services: ["mqtt:want"]`) for `sharehouse_hub` and per-resident devices. |
| `external_portal_enabled` | boolean | `false` | Enables the isolated `:8098` portal and webhook listener for non-HA housemates (also map `8098/tcp` behind a TLS reverse proxy or Cloudflare Tunnel). |
| `max_upload_mb` | integer (`5`–`50`) | `25` | Maximum streaming upload size in MiB for bill PDFs, statements, and photo attachments. |
| `ocr_engine` | `disabled`, `tesseract`, `rapidocr` | `tesseract` | Stage 2 PDF OCR engine. `rapidocr` automatically falls back to `tesseract` on hosts under 4 GB RAM. |
| `ocr_max_dpi` | integer (`150`–`300`) | `300` | Maximum PDF rasterisation DPI (capped automatically at `200` on hosts with `<= 2.5 GB` RAM). |
| `raw_artifact_retention` | `0d`, `90d`, `1y`, `7y` | `90d` | Retention window before raw PDF and EML files are purged by the daily cleanup job. |
| `bank_import_watch_enabled` | boolean | `true` | Watches `/share/sharehouse/bank_imports/` every 60 seconds for OFX, QFX, CSV, and PDF statements. |

## Secrets & Vault (`/data/vault.db`)

Never place passwords, OAuth tokens, Up Bank PATs, or API keys in the app configuration options. ShareHouse stores all credentials in the AES-256-GCM encrypted `/data/vault.db`.

- **Key Mode 1 (default)**: Uses `/data/.master.key` (`0600`) for unattended Home Assistant OS restarts. Enable **Home Assistant Encrypted Backups** for off-host confidentiality.
- **Key Mode 2 (optional passphrase KEK)**: Wraps the vault data encryption key with an Argon2id passphrase and requires an admin Ingress unlock (`POST /api/v1/vault/unlock`) after each restart.

## Gmail OAuth 2.0 PKCE Setup

To ingest utility bills from a dedicated Gmail mailbox without an IMAP App Password, ShareHouse supports Google OAuth 2.0 Authorization Code with PKCE (`S256`) and the read-only `gmail.readonly` scope.

1. In Google Cloud Console, enable the **Gmail API** and create an OAuth 2.0 client of type **Desktop app**.
2. Open the **OAuth consent screen**, add `https://www.googleapis.com/auth/gmail.readonly`, and set the publishing status to **In production**. Personal Gmail use does not require Google app verification, and publishing avoids Google's 7-day **Testing** mode refresh-token expiry.
3. In the ShareHouse Onboarding Wizard or **Settings > Email**, choose the Gmail OAuth 2.0 (`byo_gcp_gmail`) flow and enter the house Gmail address, OAuth Client ID, OAuth Client Secret, and desktop loopback redirect URI (default `http://127.0.0.1`).
4. Click **Connect Gmail via Google OAuth** (`POST /api/v1/email/accounts/{account_id}/gmail-oauth/start`) to generate the PKCE consent link, open it in your browser, and approve read-only Gmail access.
5. Copy the redirected `http://127.0.0.1/?state=...&code=...` URL from your browser's address bar (even if the browser displays a connection-refused page) and paste it into ShareHouse to complete token exchange (`POST /api/v1/email/accounts/{account_id}/gmail-oauth/exchange`).

ShareHouse stores the Client ID, Client Secret, and refresh token inside `/data/vault.db` and syncs incrementally via Gmail `historyId`. If Google returns a refresh token expiring in 7 days or less, ShareHouse marks the account `TOKEN_EXPIRING` and displays a warning banner so you can switch the Google Cloud app to **In production**.

## Condition Reports & Inspection Checklists

Housemates (`member` and `admin` roles) track tenancy evidence and routine inspections inside the **House Hub** page. Kitchen kiosk sessions cannot modify these records.

- **Condition Reports** (`GET` / `POST /api/v1/condition-reports`): Log timestamped room or common-area inspections for `entry_condition`, `routine_inspection`, `exit_condition`, or `damage_evidence`. Each record captures an area label, condition status (`clean_undamaged`, `fair_wear`, `pre_existing_defect`, or `needs_repair`), free-text notes, and an optional photo attachment uploaded via `POST /api/v1/attachments` (previewed via `GET /api/v1/attachments/{attachment_id}`).
- **Inspection Checklists** (`GET` / `POST /api/v1/inspection-checklists`): Create scheduled property-inspection or deep-clean checklists with per-area tasks and effort weights (`1`–`5`), optionally linked to a shared calendar event. Residents claim tasks, toggle completion, and attach proof photos via `POST /api/v1/inspection-checklists/{checklist_id}/items/{item_id}/toggle`. Checklist status updates automatically from `OPEN` to `IN_PROGRESS` and `COMPLETED`.

## Per-Person Power & Energy Meter Attribution

ShareHouse can attribute any Home Assistant power-metered device — smart plugs, EV chargers, space heaters, air conditioners, home-lab racks, or sub-circuits — directly to individual housemates alongside optional room-level sub-meters.

- **Read-Only Sensor Discovery** (`GET /api/v1/ha/power-meters`): Discovers Home Assistant `sensor.*` entities reporting energy (`Wh`, `kWh`, `MWh`, `MJ`, `GJ`) or power (`W`, `kW`, `MW`) via read-only `GET /core/api/states`. When Home Assistant Core is unreachable, entity IDs can still be entered manually.
- **Multiple Devices & Shared Attribution** (`GET` / `POST /api/v1/power-meters`, `PATCH` / `DELETE /api/v1/power-meters/{meter_id}`): Assign zero, one, or multiple meters to each resident, or share a single meter across residents using percentage shares (integer basis points `1`–`10000`, capped at `100%` total active attribution per sensor). Household admins may manage meters for any active resident; regular members may self-attribute, pause, or remove their own devices while keeping `PATCH /api/v1/privacy/me` strictly self-only.
- **Transparency & Offboarding**: Every active per-person meter appears in the household Sensor-Binding Transparency Ledger (`GET /api/v1/privacy/sensors`) and is automatically deactivated when a resident is offboarded.
- **Live Recorder Splitting & Guardrails**: When splitting electricity bills with `ha_submeter_kwh` or `hybrid_supply_plus_usage` (`use_submeter_kwh: true`), ShareHouse queries Home Assistant Recorder hourly statistics across the billing period in the house timezone, computes monotonic energy deltas (resilient to smart-plug reboots) and integrated mean power, splits shared devices with exact largest-remainder conservation, and attributes the unmetered remainder equally by occupancy. If Recorder coverage drops below `95%`, has a gap exceeding `24` hours (`SUBMETER_INCOMPLETE_DATA`), or metered usage exceeds the bill total (`SUBMETER_EXCEEDS_BILL`), ShareHouse surfaces clear warning flags and falls back safely to an occupancy-weighted split.

## Phase 2 HACS Companion Integration (`:8097`)

For native Home Assistant Core entities beyond MQTT Discovery, install the optional HACS Companion Integration (`custom_components/sharehouse/`, registered via `hacs.json` in the repository).

- **Entities & Services**: Exposes household summary and per-resident balance `sensor` entities with stable `unique_id`, a house `calendar` entity, a shared supplies `todo` list entity, Assist voice intents (`who_owes_money`, `next_bill_due`, `complete_chore`, `add_supply`), and an `import_energy_backfill` service that writes billed utility history to the Energy Dashboard (`async_add_external_statistics`).
- **Dedicated `:8097` Core Listener**: The integration connects to ShareHouse's unmapped container-internal port `:8097` (`SHAREHOUSE_CORE_INTEGRATION_ENABLED=true`, allowing HA Core `172.30.32.1`) using `Authorization: Bearer <token>` against `/api/v1/integration/bootstrap`, `/api/v1/integration/assist-query`, and `/api/v1/integration/energy-backfill`.
- **Security Isolation**: The Companion Integration never sends `X-Remote-User-*` headers, keeping `:8099` Ingress locked to `172.30.32.2`. Assist voice queries forward the caller's `ha_user_id` and enforce ShareHouse's four-role RBAC rules server-side.

## Standalone Docker Compose Mode

You can run ShareHouse outside Home Assistant OS (for Home Assistant Container or any standalone Docker host) using `docker-compose.standalone.yml` and `.env.standalone.example` from the repository root:

```sh
cp .env.standalone.example .env
# Edit .env to set STANDALONE_MODE=true and SHAREHOUSE_TIMEZONE=Australia/Brisbane
docker compose -f docker-compose.standalone.yml up -d
```

- **Zero Supervisor Dependency**: Setting `STANDALONE_MODE=true` skips the Supervisor Ingress dependency and starts the `:8098` web portal by default. Put `:8098` behind a TLS reverse proxy or Cloudflare Tunnel before exposing it outside your LAN.
- **Resource & Storage Defaults**: The Compose stack runs as non-root `sharehouse:sharehouse` with `mem_limit: 512m`, a `64m` `/tmp` tmpfs for OCR scratch space, and persistent `/data` and `/share` volumes.
- **Optional Home Assistant Core Connection**: Set `HA_URL` and `HA_LONG_LIVED_TOKEN` in `.env` when `SUPERVISOR_TOKEN` is absent to keep Home Assistant `todo.*`, `calendar.*`, and notification integrations working in standalone mode.
