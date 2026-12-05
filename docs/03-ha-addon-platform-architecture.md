# 03 — Home Assistant App (Add-on) Platform Architecture

> **App Slug**: `sharehouse` · **Target Version**: `"1.0.0"` · **Minimum HA Core**: `2026.2.0` (recommended Supervisor `2026.10.2+` for server-side `panel_admin` enforcement and HA Core `2026.8+` for native iframe safe-area insets)
> **Features Covered**: **F07** (2026 HA App Packaging & Manifest Spec), **F10** (Phased Hybrid HA Ecosystem Integration), **F11** (Hardware Resource Budgets & SQLite Backup Safety)
> **Related M2 Specifications & Documents**: [`specs/config.yaml`](../specs/config.yaml) · [`specs/repository.yaml`](../specs/repository.yaml) · [`specs/apparmor.txt`](../specs/apparmor.txt) · [`04-security-privacy-and-auth.md`](./04-security-privacy-and-auth.md) · [`PROJECT.md`](../PROJECT.md)

---

## Executive Summary

**ShareHouse** (`slug: sharehouse`) is engineered from first principles as a modern **2026 Home Assistant App (Add-on)** that achieves the maximum **8 / 8 Supervisor Security Rating**, runs comfortably inside a **≤ 120 MB idle / ≤ 300 MB peak RAM** envelope on Home Assistant Green (4 GB RAM / 32 GB eMMC) and Raspberry Pi 4 (2–4 GB), and integrates deeply into the Home Assistant ecosystem without brittle hacks or mandatory HACS dependencies on day one.

This document specifies the complete platform architecture across three domains:
1. **2026 Home Assistant App Packaging & Distribution (F07)**: Multi-arch (`aarch64`, `amd64`) OCI image built from a single `Dockerfile` (`FROM ghcr.io/home-assistant/base:3.24`, zero deprecated `build.yaml` or `codenotary`), S6-Overlay v3 non-root privilege drop, deterministic SHA-1 Repo ID (`6c1fb5b4`), and manifest verification against `PROJECT.md § Interface Contract #1`.
2. **Phased Hybrid Home Assistant Ecosystem Integration (F10)**: Phase 1 Core REST/WebSocket API + optional MQTT Discovery (`services: ["mqtt:want"]`) with Parent/Child Devices (`sharehouse_hub` + `sharehouse_resident_<id>`), Companion App actionable notifications (`SH_<DOMAIN>_<ENTITY_ID>_<ACTION>`), and all 10 canonical `sharehouse_*` events — explicitly rejecting transient REST `POST /core/api/states/*` — followed by an optional Phase 2 HACS Companion Integration (`discovery: ["sharehouse"]`) for native `calendar`, `todo`, Assist voice intents, Energy Dashboard historical backfill, and `my.home-assistant.io/redirect/oauth`.
3. **Hardware Resource Budgets, Reconciled PDF/OCR Stack & SQLite WAL Backup Safety (F11)**: eMMC wear minimization (`tmpfs: true`, `max_upload_mb: 25`, `raw_artifact_retention: "90d"`), permissive-license PDF/OCR stack (`pikepdf` + `pdfplumber` + `pypdfium2` + `pyzbar` + serialized 1-thread Tesseract 5, excluding AGPL-3.0 `PyMuPDF` and RAM-heavy `Docling`/`PaddleOCR`), and atomic `backup: cold` (`timeout: 30`) in v1.0 with an explicit v1.1 `backup: hot` + `VACUUM INTO` upgrade path.

---

## 1. 2025–2026 Home Assistant Platform Baseline & Breaking Changes (F07)

Home Assistant's App (Add-on) platform underwent major modernization between May 2025 and October 2026. ShareHouse conforms natively to every 2026 requirement rather than carrying legacy 2022–2024 boilerplate.

| Platform Shift | Effective Version / Date | Concrete Architectural Impact on ShareHouse | Authoritative Source |
|---|---|---|---|
| **Add-ons renamed to "Apps"** | HA 2026.2 (Feb 2026) | User-facing UI, Store, and official developer documentation (`contributors.home-assistant.io/apps/`) use **"Apps"** (we write "Home Assistant App (Add-on)" for search discoverability). Underlying Supervisor REST API paths remain `/addons` and `/store/addons`. Manifest `map` types are modernized to `app_config` (replaces deprecated `addon_config`), `all_app_configs` (`all_addon_configs`), `local_apps` (`addons`), and `homeassistant_config` (`config`). | [HA Apps Docs](https://contributors.home-assistant.io/apps/), [Supervisor API](https://contributors.home-assistant.io/apps/supervisor-api/) |
| **32-bit architectures dropped (`i386`, `armhf`, `armv7`)** | Deprecated May 2025; dropped HA 2025.12 (Dec 2025) | [`specs/config.yaml`](../specs/config.yaml) declares **ONLY** `arch: [aarch64, amd64]`. Listing legacy 32-bit architectures emits deprecation warnings/errors in `home-assistant/builder` 2026.x and Supervisor. | [HA Deprecation Blog](https://www.home-assistant.io/blog/2025/05/22/deprecating-core-and-supervised-installation-methods-and-32-bit-systems/), [App Configuration Reference](https://contributors.home-assistant.io/apps/reference/configuration/) |
| **Core & Supervised install methods unsupported** | HA 2025.12 | Only **Home Assistant OS (HAOS)** (full Supervisor + Apps + Ingress) and **Home Assistant Container** (no Supervisor/Apps) remain officially supported. ShareHouse targets HAOS as its primary distribution and isolates Supervisor calls behind thin adapters so an optional standalone Docker Compose mode can serve HA Container users in the future. | [HA Deprecation Blog](https://www.home-assistant.io/blog/2025/05/22/deprecating-core-and-supervised-installation-methods-and-32-bit-systems/) |
| **`build.yaml` & `codenotary` deprecated; `BUILD_FROM` removed by default** | Supervisor 2026.04.0 (Oct 2026 docs) | ShareHouse ships **NO `build.yaml`** and **NO `codenotary`** key. Multi-arch base image `FROM ghcr.io/home-assistant/base:3.24`, build `ARG`s, and OCI `LABEL`s live directly inside `Dockerfile`. Published as a single multi-arch OCI manifest (`image: "ghcr.io/sharehouse-ha/sharehouse"`, with no `{arch}-` prefix). | [Dockerfile Guide](https://contributors.home-assistant.io/apps/guides/dockerfile/), [Publishing Guide](https://contributors.home-assistant.io/apps/guides/publishing/) |
| **LAN routing to `hassio` network security advisory** | Supervisor 2026.03.2 | Host firewall rules were introduced after a 2026 advisory demonstrated that `host_network` apps exposing unauthenticated endpoints on the `hassio` network could be reached via LAN routing. ShareHouse enforces `host_network: false` and restricts its `:8099` Ingress listener strictly to Supervisor IP `172.30.32.2`. | [HA Secure Apps Guide](https://contributors.home-assistant.io/security/guides/apps/) |
| **Server-side `panel_admin` enforcement on Ingress** | Supervisor 2026.10.2 | `panel_admin` defaults to `true` and is enforced server-side on Ingress sessions (not merely sidebar visibility; see `hassio-addons/app-mealie#56`). Because non-admin housemates must access ShareHouse via the HA sidebar and Companion App, `panel_admin: false` is mandatory in [`specs/config.yaml`](../specs/config.yaml). | [App Configuration Reference](https://contributors.home-assistant.io/apps/reference/configuration/), [app-mealie#56](https://github.com/hassio-addons/app-mealie/issues/56) |
| **Iframe safe-area handling** | HA Core 2026.8 (Aug 2026) | HA 2026.8 applies default safe-area padding around app iframes; ShareHouse's React 19 SPA opts into native mobile notch and bottom-bar inset management via `window.parent.postMessage({ type: "home-assistant/subscribe-properties", handleSafeArea: true }, "*")` with graceful fallback on HA `2026.2`–`2026.7`. | [HA 2026.8 Frontend Updates](https://developers.home-assistant.io/blog/2026/07/31/frontend-component-updates-2026.8/) |

### Critical Manifest Pitfalls Engineered Out by Design
1. **Unquoted YAML Version Bug**: Writing `version: 1.10` parses in YAML as float `1.1`, breaking Docker image tag pulls and SemVer sorting. ShareHouse strictly quotes `version: "1.0.0"` and asserts `isinstance(cfg["version"], str)` in CI.
2. **Silently Ignored Unknown Keys**: Supervisor's manifest validator silently drops unknown keys with **zero warning** — a typo such as `pannel_admin: false` leaves `panel_admin: true` active and locks out every non-admin housemate. CI validates [`specs/config.yaml`](../specs/config.yaml) against the strict allowlist of documented Supervisor keys.
3. **Recursive `config.yaml` Repository Scanner**: Supervisor recursively scans the entire Git repository at any depth for `config.yaml`, `config.yml`, or `config.json`, skipping **only** hidden directories (`.git`, `.github`) and `rootfs/`. ShareHouse never places internal application config files named `config.yaml` outside `rootfs/`.

---

## 2. System Platform Architecture Overview

The diagram below illustrates the full HAOS runtime topology, network isolation boundaries, dual HTTP listeners, S6-Overlay v3 supervision, and storage mounts.

```mermaid
flowchart TB
    subgraph Clients["Clients and Entry Points"]
        HAUI["HA Web and Companion App\n(Admin and Non-Admin Housemates)"]
        ExtBrowser["External Browser / Mobile\n(Non-HA Housemates and Former Tenants)"]
    end

    subgraph HAOS["Home Assistant OS Host (aarch64 / amd64)"]
        Core["Home Assistant Core\n(REST API, WebSocket, Recorder, person.*, notify.mobile_app_*)"]
        Sup["HA Supervisor (172.30.32.2)\n(Ingress Proxy, Auth API, Watchdog, Backups)"]
        MQTT["Mosquitto Broker (Optional)\n(services: mqtt:want)"]
        RevProxy["User Reverse Proxy / CF Tunnel / Tailscale\n(Optional TLS Termination)"]

        subgraph Container["ShareHouse App Container (slug: sharehouse, host_network: false, AppArmor 8/8)"]
            S6["S6-Overlay v3 (PID 1, init: false)\noneshot: init-sharehouse -> longrun: sharehouse"]
            IngressSrv["Ingress Listener :8099\n(Allow 172.30.32.2 Only, Fail-Closed X-Remote-User-Id)"]
            ExtSrv["Opt-in External Portal :8098\n(ports 8098/tcp: null by default; Independent Auth)"]
            App["FastAPI + Uvicorn (1 worker) + APScheduler\nStatic React 19 Vite SPA + 1-Thread PDF/OCR Worker"]

            subgraph Storage["Persistent and Ephemeral Mounts"]
                Data["/data (RW, Backed Up)\nsharehouse.db (WAL), vault.db (AES-256-GCM), attachments/"]
                Share["/share/sharehouse/bank_imports/ (RW)\nAppArmor-Confined OFX/CSV/PDF Watch Folder"]
                AppCfg["/config (app_config, RW, Backed Up)\nCustom Vendor YAML Templates"]
                Tmpfs["/tmp (tmpfs: true, RAM)\nSize-Capped Transient PDF/OCR Scratch"]
            end
        end
    end

    HAUI -->|"HTTPS + ingress_session"| Core
    Core -->|"Validate session + panel_admin: false"| Sup
    Sup -->|"X-Ingress-Path + X-Remote-User-Id"| IngressSrv
    ExtBrowser -->|"HTTPS"| RevProxy
    RevProxy -.->|"Opt-in Only"| ExtSrv

    S6 --> App
    IngressSrv --> App
    ExtSrv --> App

    App <-->|"Bearer SUPERVISOR_TOKEN"| Core
    App -.->|"X-Supervisor-Token POST /auth"| Sup
    Sup -->|"GET /api/health Watchdog"| IngressSrv
    App <-.->|"MQTT Discovery + LWT"| MQTT

    App --> Data
    App --> Share
    App --> AppCfg
    App --> Tmpfs
```

---

## 3. Multi-Arch OCI Image, S6-Overlay v3 & Repository Architecture (F07)

### 3.1 Multi-Arch `Dockerfile` Design (Zero `build.yaml`)
ShareHouse is built via a single two-stage `Dockerfile` published as a unified multi-architecture OCI manifest (`linux/amd64`, `linux/arm64`) at `ghcr.io/sharehouse-ha/sharehouse:<version>`:

- **Stage 1 (`frontend-builder`)**: `FROM node:22-alpine AS frontend-builder` compiles the React 19 + TypeScript + Tailwind CSS + shadcn/ui SPA using Vite with `base: './'` (mandatory relative asset paths for HA Ingress `/api/hassio_ingress/<token>/`). The compiled static bundle (`dist/`) is copied into `/app/static/` in Stage 2, consuming **0 MB of Node.js runtime RAM** in production.
- **Stage 2 (`runtime`)**: `FROM ghcr.io/home-assistant/base:3.24` (official Alpine-based HA base image bundling S6-Overlay v3, Bashio, Tempio, `jq`, `curl`, `tzdata`, CA certificates, and `jemalloc`).
  - Installs Python 3.12+ into `/opt/venv`, system libraries `qpdf` (for `pikepdf`), `tesseract-ocr` + `tesseract-ocr-data-eng`, `zbar` (for `pyzbar` EPC/Swiss QR decoding), `libffi`, and pinned Python wheels: `fastapi`, `uvicorn[standard]`, `sqlalchemy`, `alembic`, `apscheduler`, `pdfplumber`, `pikepdf`, `pypdfium2`, `pyzbar`, `cryptography`, `argon2-cffi`, `httpx`, `aiomqtt`, `pydantic`.
  - Explicitly excludes `PyMuPDF` (AGPL-3.0), `docling`, and `paddlepaddle` (see §6.3).
  - Creates unprivileged system account `sharehouse:sharehouse` (`uid 1000`, `gid 1000`), sets `/app` read-only (`root:root`, `0555`/`0444`), sets `ENV PYTHONDONTWRITEBYTECODE=1` (paired with build-time `python -m compileall /app`) so read-only `/app` (`deny /app/** w,` in [`specs/apparmor.txt`](../specs/apparmor.txt)) never triggers noisy `__pycache__` AppArmor denials at runtime, embeds OCI labels (`org.opencontainers.image.*`) directly in `Dockerfile`, and executes `COPY rootfs /` with executable bits set on S6 scripts.
  - Built and pushed via `home-assistant/builder` (2026.x) / `docker buildx`, optionally signed via GitHub Actions Cosign (`id-token: write`) for software supply-chain attestation (noting Supervisor does not currently award a security-rating bonus for Cosign).

### 3.2 S6-Overlay v3 Process Supervision & Non-Root `0600` `/data/options.json` Projection
- **`init: false` is mandatory** in [`specs/config.yaml`](../specs/config.yaml) (and `host_pid` remains `false`). S6-Overlay v3 enforces running as PID 1 and immediately aborts startup if Supervisor injects Docker's default `init: true` wrapper.
- **S6 Service Graph** under `rootfs/etc/s6-overlay/s6-rc.d/`:
  1. **`init-sharehouse/`** (`type: oneshot`, `dependencies.d/base`, `up`):
     - Executes briefly as `root` at container boot before any HTTP listener opens.
     - **Resolves Supervisor's `0600` `/data/options.json` non-root edge case**: Supervisor creates `/data/options.json` owned by `root:root` with mode `0600`. If FastAPI dropped directly to `sharehouse:sharehouse`, reading `/data/options.json` would fail with `PermissionError` (`EACCES`). `init-sharehouse` reads and validates the non-secret bootstrap options via Bashio (`bashio::config` / `jq`), creates `/run/sharehouse` (`chmod 0700`, `chown sharehouse:sharehouse`), and writes a clean runtime projection to **`/run/sharehouse/runtime-options.json`** (`chmod 0600`, `chown sharehouse:sharehouse`). Supervisor's `/data/options.json` remains untouched and write-protected (`deny /data/options.json w,` in [`specs/apparmor.txt`](../specs/apparmor.txt)).
     - Ensures persistent directories `/data/attachments`, `/data/backup`, `/data/cache`, `/data/tmp`, `/config/vendor_templates`, and `/share/sharehouse/bank_imports` exist with `sharehouse:sharehouse` ownership, and initializes `/data/.master.key` (`0600`, `sharehouse:sharehouse`) if absent and passphrase-KEK mode is not enabled.
     - **Backup Restore Guard**: Checks whether `/data/backup/sharehouse_snapshot.db` (or `vault_snapshot.db`) exists while the live `.db` is absent (v1.1 hot-backup restore path), atomically moves the snapshot into place, unlinks any stale `*-wal` / `*-shm` files, and runs `PRAGMA integrity_check;` before proceeding.
     - Executes database schema migrations (`alembic upgrade head`) under `s6-setuidgid sharehouse` so the database is never modified as `root`.
  2. **`sharehouse/`** (`type: longrun`, `dependencies.d/init-sharehouse`, `run`, `finish`):
     - `run`: Sets `OMP_THREAD_LIMIT=1` (bounding Tesseract threads), preserves `SUPERVISOR_TOKEN` in process environment only, and invokes `exec s6-setuidgid sharehouse /opt/venv/bin/python -m sharehouse.main` — permanently dropping all Linux capabilities (`CapEff = 0`, `CapPrm = 0`). Starts single-process Uvicorn (`--workers 1`) on `:8099` (Ingress, peer IP `172.30.32.2` allowlist) and conditionally opens `:8098` ONLY when `external_portal_enabled: true`.
     - `finish`: Logs non-zero exit codes cleanly to stdout/stderr (surfaced in the HA App Log tab) and instructs the S6 supervision tree to halt on fatal errors so Supervisor Watchdog and restart policies act deterministically.
  3. **`user/contents.d/`**: Empty marker files `init-sharehouse` and `sharehouse`.
- **Mandatory Unix LF Line-Ending Enforcement**: All shell and S6 scripts in `rootfs/` MUST use LF (`\n`) line endings (enforced via `.gitattributes` and CI linting); CRLF (`\r\n`) causes opaque S6-Overlay v3 boot failures.

### 3.3 Repository Layout & Deterministic SHA-1 Repo ID
```text
ha-app-sharehouse/                   # Git repository root
├── repository.yaml                  # HA App Store repository metadata (specs/repository.yaml)
├── README.md                        # Repository overview + my.home-assistant.io add-repo badge
└── sharehouse/                      # App directory (MUST match slug: sharehouse)
    ├── config.yaml                  # Canonical 2026 App manifest (specs/config.yaml)
    ├── Dockerfile                   # Multi-arch OCI build (FROM ghcr.io/home-assistant/base:3.24)
    ├── apparmor.txt                 # Custom AppArmor profile (+1 security rating -> 8/8)
    ├── README.md                    # Pre-install App Store overview
    ├── DOCS.md                      # Post-install Documentation tab
    ├── CHANGELOG.md                 # Reverse-chronological release notes
    ├── icon.png                     # 128x128 px square PNG (light & dark theme friendly)
    ├── logo.png                     # ~250x100 px PNG (light & dark theme friendly)
    ├── translations/
    │   └── en.yaml                  # UI labels: configuration.<opt>.{name,description}, network.<port>
    └── rootfs/                      # Skipped by Supervisor config scanner; copied to / in Dockerfile
        ├── usr/local/bin/
        │   ├── backup-pre.sh        # v1.1 optional hot-backup VACUUM INTO hook
        │   └── backup-post.sh       # v1.1 optional hot-backup cleanup hook
        └── etc/s6-overlay/s6-rc.d/
            ├── init-sharehouse/     # type: oneshot, dependencies.d/base, up
            ├── sharehouse/          # type: longrun, dependencies.d/init-sharehouse, run, finish
            └── user/contents.d/     # empty marker files: init-sharehouse, sharehouse
```

- **Supervisor Repo ID Derivation Formula**:
  `repo_id = hashlib.sha1(git_repository_url.encode("utf-8")).hexdigest()[:8]` (lowercase 8-character hex prefix; includes `#branch` suffix if tracking a non-default branch).
- **Verified Canonical Identity**:
  - Repository URL (`specs/repository.yaml`): `https://github.com/sharehouse-ha/ha-app-sharehouse`
  - Derived Repo ID: **`6c1fb5b4`**
  - Full Supervisor App Slug: **`6c1fb5b4_sharehouse`**
  - Internal `hassio` Docker DNS Hostname: **`6c1fb5b4-sharehouse`**
- **URL Immutability Rule**: Once published, the Git repository URL MUST NEVER be renamed or moved without a migration notice — changing the URL alters the SHA-1 Repo ID, causing Supervisor to treat the app as a brand-new duplicate installation and stranding existing users' `/data` volumes.

---

## 4. Manifest Design (`specs/config.yaml`) & 8/8 Security Rating Breakdown (F07)

### 4.1 Key Manifest Decisions
Full machine-readable specifications live in [`specs/config.yaml`](../specs/config.yaml) and [`specs/repository.yaml`](../specs/repository.yaml):

- **Identity & Targets**: `slug: sharehouse`, `version: "1.0.0"`, `arch: [aarch64, amd64]`, `homeassistant: "2026.2.0"`, `stage: stable`.
- **Ingress (`:8099`)**: `ingress: true`, `ingress_port: 8099`, `ingress_stream: true` (streams up to `max_upload_mb: 25` PDFs without Supervisor buffering the body in RAM), `panel_admin: false` (permits non-admin housemates under Supervisor 2026.10.2+).
- **Opt-In External Portal (`:8098`)**: `ports: {"8098/tcp": null}` — completely disabled by default with **0 security penalty**. Enabling requires the head tenant both to assign a host port in the HA Network tab AND set `external_portal_enabled: true` (behind a TLS reverse proxy, Cloudflare Tunnel, or Tailscale).
- **Health Watchdog**: `watchdog: "http://[HOST]:[PORT:8099]/api/health"` probes `/api/health` (an unauthenticated liveness alias of `/api/v1/health` that verifies DB/event-loop responsiveness without leaking household data) and triggers automatic Supervisor restart on HTTP `>= 300` or TCP failure.
- **Modern 2026 Folder Mappings (`map`)**:
  - `{type: share, read_only: false, path: /share}` — enables `/share/sharehouse/bank_imports/` watch folder for offline OFX/QFX/CSV/PDF bank exports; [`specs/apparmor.txt`](../specs/apparmor.txt) confines container read/write strictly to `/share/sharehouse/bank_imports/**` (with directory-only `/share/sharehouse/`; never `/share/**`). Zero security rating penalty.
  - `{type: app_config, read_only: false, path: /config}` — modern 2026 replacement for deprecated `addon_config`; exposes HA-backed-up `/config/vendor_templates/` for user-supplied custom bill parser YAML templates (`docs/05-email-ingestion-and-bill-parsing.md`). Zero security rating penalty.
- **Home Assistant APIs**: `homeassistant_api: true`, `auth_api: true`, `hassio_api: false` (with `hassio_role` omitted). Note that `/addons/self/info`, `/services/mqtt`, `/auth`, and `/discovery` are accessible without `hassio_api: true`, and `POST http://supervisor/auth` MUST pass `SUPERVISOR_TOKEN` in `X-Supervisor-Token` (never `Authorization: Bearer`).
- **Zero Secrets in `options` / `schema`**: The 10 declared options (`log_level`, `default_currency`, `timezone`, `mqtt_discovery_enabled`, `external_portal_enabled`, `max_upload_mb: 25`, `ocr_engine`, `ocr_max_dpi`, `raw_artifact_retention: "90d"`, `bank_import_watch_enabled`) contain **zero credentials**. All IMAP passwords, OAuth refresh tokens, Up Bank PATs, CDR keys, webhook secrets, LLM API keys, and PDF unlock passwords live in AES-256-GCM `/data/vault.db` (detailed in [`04-security-privacy-and-auth.md`](./04-security-privacy-and-auth.md)).

### 4.2 Mathematical Supervisor Security Rating `8 / 8` Breakdown
Verified against the official [Home Assistant App Security Rating Reference](https://contributors.home-assistant.io/apps/reference/security-rating/) (score clamped to `[1, 8]`):

| Factor | ShareHouse `specs/config.yaml` Setting | Points | Rationale & Verification Notes |
|---|---|---:|---|
| **Base Score** | Default starting score | `+5` | All Home Assistant Apps begin at `5`. |
| **Exclusive Access Bonus** | `ingress: true` (with `ports: {"8098/tcp": null}`, `auth_api: true`) | `+2` | Priority order is exclusive: `ingress: true` (`+2`) OR no exposed ports (`+1`) OR `auth_api: true` (`+1`). Mapping `"8098/tcp": null` (disabled by default) incurs `0` penalty; `auth_api: true` incurs `0` penalty and does not stack with `+2`. |
| **Custom AppArmor Profile** | `apparmor: true` + `sharehouse/apparmor.txt` | `+1` | Awarded once installed and loaded into kernel AppArmor (App Store preview displays `7/8` pre-install; installed `rating_security == 8`). |
| **Host Network Penalty** | `host_network: false` | `0` | Avoids `-1` penalty and mitigates Supervisor 2026.03.2 LAN routing advisory. |
| **Supervisor Role Penalty** | `hassio_api: false`; `hassio_role` omitted | `0` | Avoids `manager` (`-1`) and `admin` (`-2`) penalties. |
| **Core API Access** | `homeassistant_api: true` | `0` | Currently `0` penalty (tracked for future least-privilege scoping under `supervisor#7391`; mitigated by non-root execution, AppArmor, and strict token hygiene). |
| **Privileged Capabilities / Host Access** | None (`full_access`, `docker_api`, `host_pid`, `privileged`, `NET_ADMIN`, `SYS_ADMIN`, `SYS_MODULE`, `SYS_PTRACE`, `SYS_RAWIO`, `DAC_READ_SEARCH`, `NET_RAW`, `BPF` all absent) | `0` | Zero capability or protection-mode penalties; explicitly denied inside [`specs/apparmor.txt`](../specs/apparmor.txt). |
| **Total Security Rating** | **Installed ShareHouse App** | **`8 / 8`** | Maximum possible Home Assistant Supervisor Security Rating. |

### 4.3 Ingress SPA, Dynamic PWA Manifest & HA 2026.8 Safe-Area Contract
Full authentication, RBAC, and CVE-2025-11360 defenses are detailed in [`04-security-privacy-and-auth.md`](./04-security-privacy-and-auth.md). At the platform integration layer:
- **Relative Asset Paths**: Vite builds with `base: './'` so all static JS/CSS/font bundles resolve cleanly beneath `/api/hassio_ingress/<permanent-install-token>/`.
- **API Base Path**: All SPA requests target relative `./api/v1/...` (resolved under `X-Ingress-Path` when behind Ingress, or `/api/v1/...` on `:8098`).
- **Validated & Escaped `X-Ingress-Path`**: FastAPI validates `X-Ingress-Path` with `re.fullmatch(r"\A/api/hassio_ingress/[A-Za-z0-9_-]{8,128}\Z", path)` (preventing Python `$` trailing-`\n` acceptance), applies **HTML attribute escaping** (`html.escape(path, quote=True)` escaping `&`, `<`, `>`, `"`, `'`) when rendering `<meta name="ingress-path" content="...">` into `index.html`, and applies **JSON Unicode escaping** (`json.dumps` with `\u003c`, `\u003e`, `\u0026`) when embedding JSON into inline `<script>` blocks or `/manifest.webmanifest`.
- **Dynamic PWA Manifest (`supervisor#6605`)**: `/manifest.webmanifest` is generated per request using the validated `X-Ingress-Path` for `start_url` and `scope`, served with `Service-Worker-Allowed: /`, and paired with `<link rel="manifest" crossorigin="use-credentials">` plus `fetch(..., { credentials: "include" })` so HA's `ingress_session` cookie accompanies asset and API requests.
- **HA 2026.8 Iframe Safe-Area Insets**: On mount inside an iframe, the SPA sends `window.parent.postMessage({ type: "home-assistant/subscribe-properties", handleSafeArea: true }, "*")` and applies received CSS custom properties (`--safe-area-inset-*`) after validating `event.source === window.parent`.

---

## 5. Phased Hybrid Home Assistant Ecosystem Integration (F10)

### 5.1 Entity Exposure Trade-Off Matrix & Rejection of REST `POST /core/api/states/*`

| Criterion | (a) MQTT Discovery (`services: ["mqtt:want"]`) — **Phase 1 (Optional)** | (b) HACS Companion Integration (`discovery: ["sharehouse"]`) — **Phase 2 (Optional)** | (c) **REJECTED** Anti-Pattern: Transient HA Core REST (`POST /core/api/states/*`) |
|---|---|---|---|
| **Extra User Install** | None if Mosquitto + MQTT integration already installed | Yes (HACS install + 1-click Supervisor discovery confirm) | None |
| **Survives HA Core Restart** | **Yes** (retained config + HA Birth topic republish) | **Yes** (native config entry) | **NO** — entities vanish on every HA restart until re-pushed |
| **Entity & Device Registry (`unique_id`, Areas, Rename)** | **Yes** — Parent Device + Child Devices (`cdevs`) per housemate | **Yes** — full native Device & Entity Registry | **NO** — no `unique_id`; cannot rename or assign Areas in HA UI |
| **Supported Platforms** | `sensor`, `binary_sensor`, `button`, `switch`, `number`, `select`, `text`, `event`, `image` (**NO `calendar` or `todo`**) | **ALL HA platforms** (`calendar`, `todo`, `sensor`, `binary_sensor`, `button`, `notify`) | Transient state strings only; no commands, calendars, or to-do |
| **Custom HA Actions & Assist Voice Intents** | No | **Yes** (native `sharehouse.*` actions + Assist intents) | No |
| **Energy Dashboard Historical Backfill** | No (live monotonic counters only) | **Yes** (`recorder.statistics.async_add_external_statistics`) | No |
| **`my.home-assistant.io/redirect/oauth` OAuth2** | No | **Yes** (`config_entry_oauth2_flow` + Application Credentials) | No |
| **HA Core Breakage Risk** | **Very Low** (isolated container, stable MQTT spec) | **Medium** (runs inside HA Core Python process) | Low, but broken user experience |

**Architectural Decision**: ShareHouse **explicitly REJECTS** `POST /core/api/states/*` for any persistent entities. Instead, ShareHouse implements a **Phased Hybrid Architecture**:
- **Phase 1 (v1.0 — Zero HACS Required)**: Core REST/WebSocket API (`homeassistant_api: true`) + optional MQTT Discovery (`services: ["mqtt:want"]`).
- **Phase 2 (v1.1/v2.0 — Optional Power-User Extension)**: HACS Companion Custom Integration (`discovery: ["sharehouse"]`) layering native `calendar`, `todo`, Assist voice intents, Energy Dashboard historical backfill, and HA-native OAuth2 callbacks on top of the exact same `/api/v1` backend contract.

### 5.2 Phase 1A: Home Assistant Core REST & WebSocket API (`homeassistant_api: true`)
ShareHouse communicates with HA Core via `http://supervisor/core/api/*` and `ws://supervisor/core/websocket` using `Authorization: Bearer ${SUPERVISOR_TOKEN}`. Supervisor blocks `hassio/*` and `supervisor/*` commands across `/core/*`, while `/core/*` operates with HA Core administrator privileges — making `SUPERVISOR_TOKEN` a high-value secret that is never logged, written to disk, or exposed to subprocesses.

#### Core Reads & Optional Existing-Entity Sync
- **Opt-In Coarse Presence (`person.*`)**: Reads coarse `home` / `away` state solely for residents who explicitly opt in, powering away-mode chore deferral and optional occupancy hints (strictly respecting the anti-surveillance trust model in `docs/02-user-personas-ux-and-governance.md`).
- **Smart-Meter & Energy Statistics (`sensor.*`, `recorder.get_statistics`)**: Reads user-selected utility meters or sub-meters (e.g., EV charger or bedroom air-conditioner `kWh` sensors) for live bill estimation and optional sub-meter utility attribution (`docs/06-financial-ledger-and-splitting-engine.md`).
- **Admin/Owner Resolution (`config/auth/list`)**: Calls Core WebSocket `config/auth/list` (cached with 5-minute TTL + refresh-on-miss) to resolve `is_owner` and `is_admin` flags for `X-Remote-User-Id` until Supervisor `#7398` (`X-Remote-User-Groups`) ships.
- **Sync to Existing User `todo.*` & `calendar.*` Entities**:
  - `POST /core/api/services/todo/add_item` and `POST /core/api/services/todo/get_items?return_response` for shared consumables sync with a household's existing shopping list.
  - `POST /core/api/services/calendar/create_event` for bill due dates and chore schedules on a user-chosen `calendar.*`.
  - **CRITICAL HA Calendar API Workaround**: `calendar.delete_event` and `calendar.update_event` do **NOT** exist as Core REST services — deletion is **WebSocket-only** (`calendar/event/delete` over `ws://supervisor/core/websocket`), AND `calendar.get_events` omits the event `uid`. To update or delete a synced calendar event, ShareHouse MUST query `GET /core/api/calendars/<entity_id>?start=<iso>&end=<iso>` to obtain the event `uid`, execute WS `calendar/event/delete`, and recreate the event on update.

#### Companion App Actionable Notifications
Dispatched via `POST http://supervisor/core/api/services/notify/mobile_app_<device_id>` with `data.actions` (`action`, `title`, `uri`, `behavior: textInput`, `destructive`, `authenticationRequired`, `tag`):

- **Canonical Action ID Format (`PROJECT.md § Interface Contract #5`)**:
  `SH_<DOMAIN>_<ENTITY_ID>_<ACTION>`
  - Bills: `SH_BILL_42_APPROVE`, `SH_BILL_42_MARK_PAID`, `SH_BILL_42_DISPUTE`
  - Payments: `SH_PAYMENT_108_CONFIRM`, `SH_PAYMENT_108_REJECT`
  - Chores: `SH_CHORE_19_COMPLETE`, `SH_CHORE_19_SKIP`, `SH_CHORE_19_SWAP`
  - CDR Consent Renewal: `SH_CDR_3_RENEW`
- **Mandatory Platform & Security Guardrails**:
  1. **Android 3-Action Cap**: Android Companion App truncates payloads exceeding **3** action buttons (iOS supports ~10). ShareHouse enforces a hard limit of `<= 3` actions per notification across all notification templates.
  2. **Strict `event.context.user_id` Verification**: ShareHouse subscribes to `mobile_app_notification_action` over `ws://supervisor/core/websocket`. Before mutating any state, the handler maps `event.context.user_id` to an active Resident and verifies RBAC authorization for that specific `(domain, entity_id, action)` (e.g., only `admin` can execute `SH_BILL_<id>_APPROVE`; only the assigned resident or `admin` can mark their own share paid). Unauthorized events are rejected and recorded in `audit_events`.
  3. **iOS Background-Drop Mitigation (`home-assistant/iOS#6266`)**: When an iOS resident taps an actionable button during flaky cellular/background transitions, iOS can abort the callback with `NSURLErrorDomain -999` without retrying, silently dropping the tap. Mitigations:
     - Every action handler is idempotent on `(action_id, entity_id, state_version)`.
     - Every actionable prompt is mirrored in ShareHouse's in-app **Pending Confirmations Queue** (pinned at top of dashboard).
     - Upon confirmed state mutation, ShareHouse sends a replacement/silent notification with matching `tag` (`SH_<DOMAIN>_<ENTITY_ID>`) or `clear_notification` command so stale action buttons vanish cleanly.

#### Canonical 10 Custom Home Assistant Events (`PROJECT.md § Interface Contract #5`)
Fired via `POST http://supervisor/core/api/events/<event_type>` so house admins can build arbitrary HA automations (kitchen speaker TTS reminders, wall-tablet alerts, smart-light nudges):

| # | Event Type | Trigger Condition | Key Payload Fields |
|---|---|---|---|
| 1 | `sharehouse_bill_received` | New utility bill ingested via email, webhook, or manual upload | `bill_id`, `vendor_name`, `category`, `new_charges_cents`, `currency`, `due_date`, `extraction_tier` |
| 2 | `sharehouse_bill_needs_review` | Bill routed to HITL queue (low confidence, anomaly, encrypted PDF failure, unseen vendor, arrears) | `bill_id`, `vendor_name`, `validation_status`, `reason_codes[]`, `confidence_score` |
| 3 | `sharehouse_bill_approved` | Bill approved (HITL or trusted vendor auto-approve) and ledger splits posted | `bill_id`, `vendor_name`, `principal_cents`, `currency`, `due_date`, `approved_by_user_id`, `split_count` |
| 4 | `sharehouse_bill_due` | Scheduled reminder (`T-3d`, `T-0d`, or overdue) for unpaid bill or housemate share | `bill_id`, `vendor_name`, `due_date`, `days_until_due`, `unpaid_resident_ids[]`, `remaining_cents` |
| 5 | `sharehouse_payment_matched` | `BankTransactionEvent` matched to a bill or housemate share (pending confirmation or auto-matched) | `transaction_event_id`, `source_adapter`, `trust_level`, `amount_cents`, `currency`, `matched_entity_type`, `matched_entity_id`, `confidence` |
| 6 | `sharehouse_payment_confirmed` | Payment confirmed and settled in the double-entry ledger | `journal_entry_id`, `resident_id`, `bill_id`, `amount_cents`, `currency`, `confirmed_by_user_id`, `new_balance_cents` |
| 7 | `sharehouse_chore_due` | Assigned chore enters due or reminder window | `chore_id`, `chore_name`, `assigned_resident_id`, `due_at`, `effort_points` |
| 8 | `sharehouse_chore_completed` | Chore marked completed via UI, NFC tag, or actionable notification | `chore_id`, `chore_name`, `completed_by_resident_id`, `completed_at`, `next_assigned_resident_id` |
| 9 | `sharehouse_cdr_consent_expiring` | Australian CDR Rule 4.14 12-month consent (or EU/UK PSD2 consent) within 30d/14d/7d/1d of expiry | `bank_connection_id`, `provider`, `institution_name`, `expires_at`, `days_remaining` |
| 10 | `sharehouse_arrears_detected` | Ingested bill carries `previous_balance_cents > 0` (especially if prior bill was marked Paid) | `bill_id`, `vendor_name`, `previous_balance_cents`, `prior_bill_marked_paid`, `currency` |

### 5.3 Phase 1B: Optional MQTT Discovery (`services: ["mqtt:want"]`)
- **Graceful Auto-Discovery**: When `mqtt_discovery_enabled: true`, ShareHouse queries `GET http://supervisor/services/mqtt` (`Authorization: Bearer ${SUPERVISOR_TOKEN}`). Because [`specs/config.yaml`](../specs/config.yaml) declares `mqtt:want` (not `mqtt:need`), installations without Mosquitto log a single `INFO` notice and continue running normally with zero errors.
- **Canonical Topic Contract (`PROJECT.md § Interface Contract #5`)**:
  - Discovery config topic: `homeassistant/<component>/sharehouse_<object_id>/config` (retained JSON payload).
  - State & attribute topics: `sharehouse/<scope>/<metric>/state` (retained) and `sharehouse/<scope>/<metric>/attributes`.
  - Command topics: `sharehouse/cmd/<action>` (e.g., `sharehouse/cmd/sync_email`, `sharehouse/cmd/sync_bank`).
  - Availability (LWT) topic: `sharehouse/status` (`online` / `offline`, configured as MQTT Last Will and Testament with `retain=True`, `qos=1`).
- **Parent Device + Child Device (`cdevs`) Topology**:
  - **Parent Device (`identifiers: ["sharehouse_hub"]`)**:
    - `sensor.sharehouse_total_unpaid_bills` (`device_class: monetary`, `unit_of_measurement: <default_currency>`)
    - `sensor.sharehouse_bills_awaiting_review` (`state_class: measurement`)
    - `sensor.sharehouse_next_bill_due` (`device_class: timestamp`, attributes: `vendor_name`, `amount_cents`)
    - `binary_sensor.sharehouse_arrears_alert` (`device_class: problem`)
    - `binary_sensor.sharehouse_email_sync_healthy` (`device_class: connectivity`)
    - `button.sharehouse_sync_emails_now` (triggers immediate IMAP/Graph/Cloudflare poll)
  - **Child Devices (`identifiers: ["sharehouse_resident_<id>"]`, `via_device: "sharehouse_hub"`)**:
    - `sensor.sharehouse_resident_<id>_net_balance` (`device_class: monetary`, positive = owed by resident, negative = credit)
    - `binary_sensor.sharehouse_resident_<id>_has_overdue` (`device_class: problem`)
    - `sensor.sharehouse_resident_<id>_next_chore` (attributes: `due_at`, `effort_points`)
- **HA Birth Topic & Ghost Entity Cleanup**:
  - Subscribes to HA Birth topic (`homeassistant/status`, configurable prefix). On `"online"`, republishes all retained discovery configs, current states, and `"online"` availability.
  - When a housemate moves out and is deactivated (or an entity is removed), ShareHouse publishes an **empty retained payload** (`""`, `retain=True`) to `homeassistant/<component>/sharehouse_<object_id>/config` so Home Assistant deletes the ghost entity cleanly from the Entity Registry.
  - Note: MQTT Discovery does **not** support `calendar` or `todo` platforms — those are delivered natively in Phase 2.

### 5.4 Sequence Diagram: Actionable Notification to Verified Ledger Settlement & MQTT Update

```mermaid
sequenceDiagram
    autonumber
    participant SH as "ShareHouse App"
    participant Core as "HA Core (REST / WS)"
    participant Phone as "Housemate Companion App"
    participant MQTT as "Mosquitto (MQTT Discovery)"

    SH->>Core: "POST /core/api/events/sharehouse_bill_approved"
    SH->>Core: "POST /core/api/services/notify/mobile_app_alex (actions: SH_BILL_42_MARK_PAID, SH_BILL_42_DISPUTE)"
    Core->>Phone: "Push Actionable Notification (tag: SH_BILL_42, max 3 actions)"
    Note over Phone: "iOS#6266 safeguard: mirrored in ShareHouse Pending Confirmations Queue"
    Phone-->>Core: "Tap SH_BILL_42_MARK_PAID"
    Core-->>SH: "WS mobile_app_notification_action (action + context.user_id)"
    SH->>SH: "Verify context.user_id == Resident(Alex), check idempotency, post JournalEntry"
    SH->>Core: "POST /core/api/events/sharehouse_payment_confirmed"
    SH->>Core: "POST /core/api/services/notify/mobile_app_alex (clear_notification tag: SH_BILL_42)"
    SH->>MQTT: "Publish updated sharehouse_resident_alex_net_balance"
```

### 5.5 Phase 2: Optional HACS Companion Custom Integration (`discovery: ["sharehouse"]`)
In Phase 2, `config.yaml` adds `discovery: ["sharehouse"]` and the App opens a **dedicated container-internal Core-API listener** on unmapped port `:8097` on the internal `hassio` Docker network (accepting HA Core `172.30.32.1`, never published to the host), announcing **both** `http://6c1fb5b4-sharehouse:8097` **and** a vault-issued app-scoped Bearer token (`core_integration` secret) in the `POST http://supervisor/discovery` JSON `config` payload — triggering a 1-click "Discovered" card in HA Settings → Devices & Services once the user installs the optional HACS integration. Listener `:8097` unconditionally strips and ignores all `X-Remote-User-*` headers so Ingress port `:8099` remains **exclusively** locked to Supervisor (`peer_ip == "172.30.32.2"` ONLY + fail-closed `X-Remote-User-Id` + Watchdog health routes) and is never weakened for HA Core traffic (see [`04-security-privacy-and-auth.md`](./04-security-privacy-and-auth.md) §1.2). Four exclusive HA capabilities are unlocked:
1. **Native `calendar` & `todo` Entities**: `calendar.sharehouse_bills`, `calendar.sharehouse_chores`, `todo.sharehouse_supplies`, and `todo.sharehouse_chores` with clean native bidirectional sync (eliminating REST/WS delete workarounds).
2. **Native HA Actions & Assist Voice Intents**: Custom `sharehouse.*` actions with `return_response` plus Assist voice sentences ("Who owes money?", "When is the electricity bill due?", "Mark take-out-bins done").
3. **Energy Dashboard Historical Utility Bill Backfill**: Invokes `recorder.statistics.async_add_external_statistics` to inject billed `kWh`/`m³`/`L` consumption and `AUD` cost backdated to the exact UTC billing interval `[period_start, period_end]` (matching official `ista_ecotrend` and `opower` integration patterns) — preventing false single-day consumption spikes on the day an email invoice arrives.
4. **HA-Native OAuth2 (`my.home-assistant.io/redirect/oauth`)**: Uses `config_entry_oauth2_flow` and Application Credentials so My Home Assistant bounces Google/Microsoft OAuth callbacks back to LAN or Nabu Casa instances in a top-level browser tab, escaping Ingress iframe restrictions for optional Gmail API OAuth2.

Because custom integrations execute inside HA Core's Python process and must track Core API churn, keeping the Companion Integration strictly optional preserves v1.0's zero-HACS stability and full container isolation.

---

## 6. Hardware Resource Budgets, eMMC Wear Minimization & Reconciled PDF/OCR Stack (F11)

### 6.1 2026 HAOS Target Hardware Matrix

| Hardware Tier | CPU / Arch | RAM | Storage | Available Headroom for ShareHouse | Operating Profile & Constraints |
|---|---|---|---|---|---|
| **Raspberry Pi 4 (2 GB — HAOS Minimum)** | 4× Cortex-A72 (`aarch64`) | 2 GB | 32 GB+ A2 SD / USB SSD | ~200–350 MB | **Hard Floor**: Idle ≤ 120 MB, Peak ≤ 250 MB. Keep `ocr_engine: tesseract` at `ocr_max_dpi: 200` (or `disabled`), 1-job semaphore, 3-page default OCR cap. |
| **Home Assistant Green** *(Primary Design Target)* | RK3566 1.8 GHz 4-core (`aarch64`) | 4 GB | **32 GB eMMC** | ~1–1.5 GB (shared with other apps) | **Primary Target**: Idle ≤ 120 MB, Peak ≤ 300 MB. Strict eMMC write-amplification hygiene (`tmpfs: true`, bounded attachments, batched polling). |
| **Raspberry Pi 4 / Pi 5 (4–8 GB)** *(HA Yellow is EOL)* | Cortex-A72/A76 (`aarch64`) | 4–8 GB | SD / NVMe SSD | ~1.5–4 GB | Comfortable for Tesseract 5 at 300 DPI or opt-in **RapidOCR (ONNX Runtime)** (`~200–400 MB` peak). |
| **Mini PC / x86_64 VM** | Intel N100+ / KVM (`amd64`) | 8–16+ GB | NVMe SSD | Abundant | Supports RapidOCR ONNX plus optional external LAN Ollama / `docling-serve` microservice offload. |

### 6.2 Container Memory & eMMC Wear-Minimization Budget
- **Memory Ceilings**: **≤ 120 MB idle RSS** / **≤ 300 MB peak RSS**, validated continuously in CI with a `docker run --memory=512m` smoke test (`docs/09-implementation-roadmap-and-testing-plan.md`).
- **Single-Process Architecture**: FastAPI + Uvicorn (`--workers 1`) + SQLAlchemy 2.0 / SQLite WAL + in-process `APScheduler`/`asyncio` + static React 19 Vite SPA. Explicitly **no embedded PostgreSQL, Redis, Celery, or multi-worker Gunicorn** (optional external PostgreSQL DSN supported for advanced multi-house deployments; SQLite WAL is the canonical zero-friction default).
- **32 GB eMMC & SD Card Wear Protection**:
  - `tmpfs: true` mounts `/tmp` in RAM for all transient PDF page renders, OCR bitmaps, and MIME unpacking — **zero flash writes** for temporary processing artifacts.
  - Strict `max_upload_mb: 25` enforcement (`schema: int(5,50)`) prevents oversized uploads or decompression bombs from exhausting `tmpfs` RAM.
  - Batched email polling (default 5–15 min) paired with SQLite `PRAGMA journal_mode = WAL`, `PRAGMA synchronous = NORMAL`, and `PRAGMA wal_autocheckpoint = 1000` minimizes fsync write amplification.
  - Privacy-minimized raw PDF/EML retention (`raw_artifact_retention: "90d"`, configurable across `0d | 90d | 1y | 7y`) with a daily purge task keeps `/data/attachments/` compact and comfortably beneath Home Assistant Cloud Backup's 5 GB archive limit.

### 6.3 Reconciled Permissive-License PDF & OCR Stack (Surveys 1 & 2)
- **Tier 1 — Native Digital Extraction (Default, ~20–60 MB RAM, < 1 s, covers > 90% of utility PDFs)**:
  - `pikepdf` (**MPL-2.0**, wraps QPDF C++) — in-memory decryption of RC4/AES-128/AES-256 password-protected utility PDFs using household passwords stored in `/data/vault.db` (zero decrypted PDFs written to disk).
  - `pdfplumber` (**MIT**, built on `pdfminer.six`) — deterministic text, layout, and table/bounding-box extraction.
  - `pypdfium2` (**Apache-2.0 / BSD-3-Clause**) — lightweight PDF page rasterization for QR scanning and OCR fallback.
  - `pyzbar` / `zxing-cpp` (**MIT / Apache-2.0**, < 20 MB RAM, < 50 ms) — 100% deterministic decoding of European EPC069-12 (GiroCode) and Swiss QR-bill (SPS 2.0) payment codes.
- **Tier 2 — Scanned PDF & Receipt Photo OCR Fallback (Serialized 1-Job Semaphore, ≤ 300 MB Peak)**:
  - **Default**: **Tesseract 5** (**Apache-2.0**, ~50–150 MB RAM, ~0.36 s/page) locked to `OMP_THREAD_LIMIT=1`, `ocr_max_dpi <= 300` (200 DPI recommended on 2 GB RPi 4), 60-second per-job timeout, and default 3-page scan cap (expandable in HITL UI).
  - **Optional (4 GB+ hosts)**: **RapidOCR (ONNX Runtime)** (**Apache-2.0**, PP-OCRv4/v5 models via native ARM64 ONNX wheels, ~200–400 MB RAM) selectable via `ocr_engine: rapidocr` for higher accuracy on skewed smartphone receipt photos.
- **Tier 3 — Optional External Offload (0 MB Local Model RAM)**:
  - LAN Ollama / `llama.cpp` JSON Schema structured output, optional PII-redacted Cloud LLM API (see [`04-security-privacy-and-auth.md`](./04-security-privacy-and-auth.md) §6), or HA `ai_task`.
- **Explicitly Excluded Components (Non-Negotiable)**:
  - **`PyMuPDF` (`fitz`)** — **EXCLUDED** due to its **GNU AGPL-3.0** dual license conflicting with permissive MIT/Apache-2.0 distribution of ShareHouse.
  - **`Docling` (IBM)** — **EXCLUDED** inside the HA App container due to multi-GB RAM spikes and memory leaks (`#2145`, `#2877`, `docling-serve#366`) that OOM-kill 2–4 GB Pi/Green hosts (viable only as an external LAN microservice).
  - **Full `PaddleOCR`** — **EXCLUDED** inside the HA App container (> 1.5 GB image footprint, ~10 s/page CPU, and documented ARM64/Pi 5 segfaults `PaddleOCR#16279`).
  - **Multi-threaded 600 DPI OCR** — **EXCLUDED** (~1.5 GB/thread RAM OOMs 2–4 GB HAOS devices; see `paperless-ngx#768`).

---

## 7. SQLite WAL Backup & Restore Safety Architecture (F11)

### 7.1 Backup Strategy Comparison Matrix

| Strategy | `config.yaml` Configuration | Atomicity & Integrity | Backup Downtime | Decision & Engineering Rationale |
|---|---|---|---|---|
| **Naive Hot Backup** *(PROHIBITED)* | `backup: hot` (default) with NO `backup_pre` hook | **CORRUPTION / EMPTY DB RISK** | 0 s | Archiving live `sharehouse.db`, `-wal`, and `-shm` at different instants during active writes or checkpoints yields snapshots that can pass `PRAGMA integrity_check` while silently losing committed tables or corrupting WAL frames. |
| **v1.0 Canonical: Cold Backup** *(SELECTED FOR v1.0)* | `backup: cold`, `timeout: 30`, `backup_exclude: ["cache/*", "tmp/*"]` | **100% Atomic** | ~5–15 s during scheduled backup | Supervisor sends `SIGTERM` → FastAPI drains requests, executes `PRAGMA wal_checkpoint(TRUNCATE)`, and closes SQLite connections within 30 s → Supervisor archives `/data` (`sharehouse.db`, `vault.db`, `attachments/`) and `/config` → restarts container. Zero hook failure modes; negligible brief pause for a household app. |
| **v1.1 Optional Zero-Downtime Upgrade: Hot + `VACUUM INTO`** | `backup: hot`, `backup_pre: /usr/local/bin/backup-pre.sh`, `backup_post: /usr/local/bin/backup-post.sh`, `backup_exclude: ["sharehouse.db", "sharehouse.db-wal", "sharehouse.db-shm", "vault.db", "vault.db-wal", "vault.db-shm", "cache/*", "tmp/*"]` | **100% Atomic** (single read transaction) | 0 s | `backup_pre` runs `VACUUM INTO '/data/backup/sharehouse_snapshot.db'` and `VACUUM INTO '/data/backup/vault_snapshot.db'`. Avoids `sqlite3.Connection.backup()`, which restarts on every concurrent write commit and can starve/hang indefinitely (`core#184106` patterns). Requires ~2× DB free space transiently; `backup_post` unlinks temp snapshots once archiving finishes. |

### 7.2 Backup & Restore Safety Flow

```mermaid
flowchart LR
    subgraph V1["v1.0 Default: backup cold (timeout 30s)"]
        C1["Supervisor triggers Backup"] --> C2["SIGTERM -> App runs PRAGMA wal_checkpoint(TRUNCATE) and exits"]
        C2 --> C3["Supervisor tars /data and /config (excludes cache/*, tmp/*)"]
        C3 --> C4["Supervisor restarts container"]
    end

    subgraph V11["v1.1 Optional Upgrade: backup hot + VACUUM INTO"]
        H1["Supervisor runs backup-pre.sh"] --> H2["SQLite VACUUM INTO /data/backup/*_snapshot.db"]
        H2 --> H3["Supervisor tars /data (excludes live *.db, *-wal, *-shm)"]
        H3 --> H4["Supervisor runs backup-post.sh (deletes temp snapshots)"]
    end

    subgraph Restore["Startup Restore Guard (init-sharehouse oneshot)"]
        R1["Container boots after HA Restore"] --> R2{"Live .db missing and snapshot.db exists?"}
        R2 -->|"Yes"| R3["Move snapshot.db to live .db"]
        R2 -->|"No"| R4["Keep live .db (normal boot or cleanly checkpointed cold-backup restore)"]
        R3 --> R5["Delete ANY stale *-wal and *-shm files BEFORE opening SQLite"]
        R5 --> R6["Run PRAGMA integrity_check; then launch FastAPI"]
        R4 --> R6
    end
```

- **Stale `-wal` / `-shm` Restore Safeguard**: On v1.1 snapshot restore (`R3 --> R5 --> R6`), leftover `sharehouse.db-wal` or `sharehouse.db-shm` files from a prior container state can silently overwrite or corrupt a restored `*_snapshot.db` the instant SQLite opens it, so `init-sharehouse` unlinks stale `-wal` and `-shm` files **only** along the snapshot-restore branch before running `PRAGMA integrity_check; == "ok"`. Conversely, normal boots and post-power-loss restarts (`R4 --> R6`) preserve existing live `-wal` and `-shm` files so SQLite crash recovery replays committed transactions intact (while v1.0 cold backups already ran `PRAGMA wal_checkpoint(TRUNCATE)` prior to archiving).
- **Backup Encryption Advisory**: Even though `/data/vault.db` is AES-256-GCM encrypted, raw bill PDFs in `/data/attachments/` and household ledger metadata in `/data/sharehouse.db` are sensitive personal financial records. ShareHouse displays a prominent onboarding reminder instructing admins to keep **Home Assistant Backup Encryption** enabled (see [`04-security-privacy-and-auth.md`](./04-security-privacy-and-auth.md) §4.3).

---

## 8. Future-Proofing for 2026–2027 Home Assistant Supervisor Roadmap (F07, F10)

ShareHouse isolates all Supervisor-specific transports behind thin Python protocol interfaces so upcoming (non-GA as of October 2026) Supervisor changes require zero domain-logic refactoring:

| Roadmap Issue | Planned HA Supervisor Change | ShareHouse Adapter Abstraction | Migration Path |
|---|---|---|---|
| **`home-assistant/supervisor#7391`** | Replace Supervisor HTTP proxy + shared admin `SUPERVISOR_TOKEN` with per-app Unix domain socket (`HOMEASSISTANT_API_SOCKET`) and least-privilege `homeassistant_api_role` (`admin` vs `user`) | `HACoreTransport` protocol (injects `httpx.AsyncClient` and WebSocket connector configured from environment) | Detect `HOMEASSISTANT_API_SOCKET` at boot; switch transport from `http://supervisor/core/api` to Unix socket (`httpx.AsyncHTTPTransport(uds=...)`) and declare minimal `homeassistant_api_role` once GA. |
| **`home-assistant/supervisor#7392`** | Migrate Ingress from Supervisor TCP proxy (`172.30.32.2:8099`) to Core-owned Unix domain socket (`ingress.sock`) | `IngressListenerFactory` in Uvicorn launcher + `IngressTrustPolicy` middleware | Support binding Uvicorn to `--uds <ingress.sock>` (bypassing TCP IP check when peer is verified Unix socket) alongside `172.30.32.2:8099` TCP mode. |
| **`home-assistant/supervisor#7398`** | Inject `X-Remote-User-Groups` header directly on Ingress requests (eliminating WS `config/auth/list` admin lookup) | `RoleResolver` interface (`ConfigAuthListResolver` default, `HeaderGroupResolver` ready) | When `X-Remote-User-Groups` is present on trusted Ingress requests, resolve `system-admin` in 0 WS round-trips; fall back to cached `config/auth/list` on older Supervisors. |
| **`home-assistant/supervisor#6605`** | PWA / Service Worker scope & credential handling behind Ingress | `DynamicManifestMiddleware` | Shipped in v1.0: dynamically generates `/manifest.webmanifest` from validated `X-Ingress-Path`, sends `Service-Worker-Allowed: /`, and passes `credentials: "include"` on frontend fetches. |
| **HA Container Compatibility** | HA Container has no Supervisor/Ingress (only HAOS + Container supported since 2025.12) | `RuntimeMode` (`haos_app` vs optional future `standalone`) | Isolating Supervisor calls inside `HACoreTransport` and `IngressAuthAdapter` allows a future `STANDALONE_MODE=true` Docker Compose profile using `:8098` auth and a user-supplied HA Long-Lived Access Token. |

---

## 9. Verified Authoritative References

Every URL below is verified from Surveys 1 and 2:

1. Home Assistant Contributors — Apps Overview: https://contributors.home-assistant.io/apps/
2. Home Assistant Contributors — App Configuration Reference (`config.yaml`): https://contributors.home-assistant.io/apps/reference/configuration/
3. Home Assistant Contributors — App Files Reference: https://contributors.home-assistant.io/apps/reference/files/
4. Home Assistant Contributors — Security Rating (1–8): https://contributors.home-assistant.io/apps/reference/security-rating/
5. Home Assistant Contributors — Build the Container Image (Base Images, S6-Overlay v3, `build.yaml` deprecation): https://contributors.home-assistant.io/apps/guides/dockerfile/
6. Home Assistant Contributors — Add Options (Schema Types, `!secret`, `app_config`): https://contributors.home-assistant.io/apps/guides/options/
7. Home Assistant Contributors — Add a Web Interface with Ingress (`172.30.32.2`, `X-Ingress-Path`, `X-Remote-User-*`): https://contributors.home-assistant.io/apps/guides/ingress/
8. Home Assistant Contributors — Talk to Home Assistant and the Supervisor (Core REST/WS Proxy, `SUPERVISOR_TOKEN`): https://contributors.home-assistant.io/apps/guides/communication/
9. Home Assistant Contributors — Share Services and Discover Integrations (`mqtt`, `discovery`): https://contributors.home-assistant.io/apps/guides/services-discovery/
10. Home Assistant Contributors — Secure Your App (Protection Mode, AppArmor, `auth_api`, Roles): https://contributors.home-assistant.io/apps/guides/security/
11. Home Assistant Contributors — Secure Apps (2026 LAN Routing Advisory & Supervisor 2026.03.2): https://contributors.home-assistant.io/security/guides/apps/
12. Home Assistant Contributors — How Apps Work (Backups: `hot`/`cold`, `backup_pre`/`post`/`exclude`): https://contributors.home-assistant.io/apps/how-apps-work/
13. Home Assistant Contributors — Presentation, Publishing & Repository Guides: https://contributors.home-assistant.io/apps/guides/presentation/ · https://contributors.home-assistant.io/apps/guides/publishing/ · https://contributors.home-assistant.io/apps/guides/repository/
14. Home Assistant Contributors — Supervisor API Reference & Services/Auth Endpoints: https://contributors.home-assistant.io/apps/supervisor-api/ · https://contributors.home-assistant.io/apps/supervisor-api/services/
15. Home Assistant Contributors — OAuth 2.0 & Application Credentials: https://contributors.home-assistant.io/core/integrations/oauth2/
16. Home Assistant Blog — Deprecating Core, Supervised & 32-bit Systems (May 22, 2025): https://www.home-assistant.io/blog/2025/05/22/deprecating-core-and-supervised-installation-methods-and-32-bit-systems/
17. Home Assistant Developer Blog — Frontend Component Updates in 2026.8 (Safe-Area Handling): https://developers.home-assistant.io/blog/2026/07/31/frontend-component-updates-2026.8/
18. Home Assistant Companion Docs — Actionable Notifications: https://companion.home-assistant.io/docs/notifications/actionable-notifications/
19. Home Assistant Docs — MQTT Integration & Device/Child-Device Discovery: https://www.home-assistant.io/integrations/mqtt/
20. Home Assistant Docs — Recorder, History & Long-Term Statistics / Energy Integrations: https://www.home-assistant.io/integrations/recorder/ · https://www.home-assistant.io/integrations/history/ · https://www.home-assistant.io/integrations/ista_ecotrend/
21. Home Assistant Hardware — Green, Yellow (discontinued), Raspberry Pi: https://www.home-assistant.io/green/ · https://www.home-assistant.io/yellow/ · https://www.home-assistant.io/installation/raspberrypi/
22. Home Assistant Supervisor Roadmap & Ecosystem Issues:
    - PWA/Ingress (`supervisor#6605`): https://github.com/home-assistant/supervisor/issues/6605
    - Core API Sockets (`supervisor#7391`): https://github.com/home-assistant/supervisor/issues/7391
    - Core-Owned Ingress (`supervisor#7392`): https://github.com/home-assistant/supervisor/issues/7392
    - `panel_admin` Server-Side Enforcement (`app-mealie#56`): https://github.com/hassio-addons/app-mealie/issues/56
    - REST API `unique_id` Limitations: https://community.home-assistant.io/t/rest-api-and-unique-id/177788
