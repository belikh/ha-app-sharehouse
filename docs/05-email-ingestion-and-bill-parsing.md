# Email Ingestion, 4-Stage Bill Parsing Pipeline & Local PII Redaction Gateway

> **Document Scope**: Features **F13** (Multi-Channel Email Ingestion Architecture), **F14** (4-Stage Cascading Bill Parsing Pipeline), **F15** (Australian Utility & Regional Bill Schema), and **F16** (Local Reversible PII Redaction Gateway).
> **Cross-Module Contracts**: Conforms strictly to `PROJECT.md` **Contract #1** (HA App & Network Identity), **Contract #2** (`ExtractedBill`), **Contract #3** (`BankTransactionEvent`), **Contract #5** (HA Events & Actionable Notifications), and **Contract #6** (Documentation Quality & Verified Citations).
> **Machine-Readable Specifications**: [bill-extraction.schema.json](../specs/bill-extraction.schema.json) · [vendor-template-example.yaml](../specs/vendor-template-example.yaml) · [bank-transaction-event.schema.json](../specs/bank-transaction-event.schema.json) · [config.yaml](../specs/config.yaml)

---

## 1. Executive Overview & Architectural Design Principles

ShareHouse (`slug: sharehouse`, architectures `["aarch64", "amd64"]`) automates the highest-friction recurring task in shared housing — reading emailed utility bills, rent invoices, and verified bank payment alerts — without requiring housemates to expose personal inboxes, pay recurring SaaS fees, or send unredacted personal data to third-party clouds.

### 1.1 Core Engineering Principles

1. **Privacy-By-Isolation First**: Rather than asking a head tenant to grant full-inbox OAuth access to a personal Gmail or Outlook account, ShareHouse defaults to a **dedicated share-house mailbox** (e.g., `42maple.bills@gmail.com` or Fastmail alias `bills@house-domain.tld`) accessed over **IMAP/TLS + App Password**, paired with narrow housemate forwarding rules. Non-bill emails are discarded immediately without persisting bodies or attachments.
2. **Zero-Mandatory-Cloud, Deterministic-First Parsing**: Roughly 80%+ of recurring utility bills parse deterministically in **< 10 ms** and **$0** via compiled YAML vendor templates ([vendor-template-example.yaml](../specs/vendor-template-example.yaml)) or **100% deterministic payment QR decoding** (EPC QR / Swiss QR-bill). Local LAN LLMs (Ollama / `llama.cpp`) and opt-in Cloud LLMs are strict fallback tiers, with Cloud LLMs permanently gated behind a **fail-closed Local Reversible PII Redaction Gateway (F16)**.
3. **Hardware-Respectful Memory Safety**: Engineered for **Home Assistant Green** (RK3566 4-core `aarch64`, 4 GB RAM, 32 GB eMMC) and **Raspberry Pi 4** (2–4 GB RAM, `aarch64`) within strict budgets of **≤ 120 MB idle RAM / ≤ 300 MB peak RAM** (see [03-ha-addon-platform-architecture.md](./03-ha-addon-platform-architecture.md)). Heavy AI layout engines (`Docling`, full `PaddleOCR`) and AGPL-3.0 copyleft PDF libraries (`PyMuPDF`) are explicitly excluded from the container.
4. **Human-in-the-Loop (HITL) Financial Trust**: Auto-approval is **OFF by default** for every newly configured vendor. Carried-over arrears, estimated meter reads, amended invoices, negative credit notes, unexpected BPAY CRN changes, and anomalous bill spikes always pause in the Ingress HITL Review Queue (`:8099`, `X-Remote-User-Id` RBAC per [04-security-privacy-and-auth.md](./04-security-privacy-and-auth.md)) before posting immutable ledger entries ([06-financial-ledger-and-splitting-engine.md](./06-financial-ledger-and-splitting-engine.md)).
5. **Encrypted Secret & Artifact Storage**: All IMAP credentials, OAuth2 refresh tokens, Cloudflare R2/KV tokens, webhook HMAC secrets, and household PDF unlock passwords are encrypted at rest with **AES-256-GCM** inside `/data/vault.db` — **never** stored in plaintext `/data/options.json`. Operational state lives in `/data/sharehouse.db` (SQLite WAL), raw PDFs/receipts in `/data/attachments/` under configurable retention TTLs, and ephemeral processing scratch in `tmpfs` (`/tmp`).

### 1.2 End-to-End Ingestion & 4-Stage Parsing Topology

```mermaid
flowchart TD
    subgraph Ingestion ["Multi-Channel Email & Document Ingestion (F13)"]
        T1["Tier 1: Dedicated Mailbox IMAP/TLS + App Password\n(UIDVALIDITY+UID Watermark / 14m IDLE Watchdog)"]
        T2["Tier 2: Microsoft Graph Device Code Flow (RFC 8628)\n(Outlook.com / M365 messages/delta)"]
        T3A["Tier 3A: Cloudflare Email Workers\n(R2/KV Outbound Poll or HMAC Webhook)"]
        T3B["Tier 3B: BYO-GCP Gmail API OAuth2\n(historyId + 7-Day Testing Trap Guardrail)"]
        MAN["Manual PDF/EML/Photo Upload\n(Ingress :8099 ingress_stream: true)"]
    end

    subgraph S1 ["Stage 1: Triage, Anti-Spoofing & Transport/Content Dedup"]
        TRIAGE["Classify: UTILITY_BILL | BANK_TRANSACTION_ALERT |\nIGNORE_NON_BILL | DUPLICATE_SKIP | QUARANTINE"]
        SPF["Bank-Alert Anti-Spoofing Gate\n(Trusted authserv-id + Aligned SPF/DKIM/DMARC +\nDirect Delivery + PayID Anti-Scam Rejection)"]
        DEDUP["Layer 1-3A Dedup\n(Transport Cursor -> Message-ID/Fallback -> Attachment SHA-256)"]
    end

    subgraph S2 ["Stage 2: Normalize, Unlock, Extract, QR & Serialized OCR"]
        HTML["HTML Sanitizer (Zero External Fetch)\n+ Forwarded-Chain Unwrapper"]
        UNLOCK["pikepdf (MPL-2.0) In-Memory Unlock\nvia /data/vault.db Password Vault"]
        PDF["pdfplumber (MIT) Native Text & Table Extraction\n(Fast-Path Exit if >= 50 chars/page)"]
        QR["pyzbar / zxing-cpp Deterministic Payment QR\n(EPC069-12 & Swiss QR-bill SPS 2.0)"]
        OCR["Serialized 1-Thread OCR Fallback\n(pypdfium2 + Tesseract 5 <=300/200 DPI / opt. RapidOCR)"]
    end

    subgraph S3 ["Stage 3: 3-Tier Structured Extraction Cascade"]
        L3A["Tier 3A: Compiled YAML Vendor Templates\n(<10 ms, $0, ~80% Recurring Bills)"]
        L3B["Tier 3B: Optional LAN Ollama / llama.cpp\n(Strict JSON Schema Constrained Decoding)"]
        PII["Fail-Closed Local Reversible PII Gateway (F16)\n(Household DB Dict + Nonce Tokens + Leak Scan)"]
        L3C["Tier 3C: Opt-In Cloud LLM API\n(Redacted-Wire Schema -> Local Re-Hydration)"]
    end

    subgraph S4 ["Stage 4: Semantic Dedup, Validation, HITL & Dispatch"]
        INV["Layer 3B Semantic Dedup & Amended-Bill Linking,\nStrict Schema + Pydantic StrictInt, Invariants & Anomalies"]
        HITL["Ingress HITL Review Queue (:8099)\n+ AuditEvent (X-Remote-User-Id)"]
        LEDGER["Double-Entry Ledger Engine\n(docs/06-financial-ledger-and-splitting-engine.md)"]
        BUS["Unified BankTransactionEvent Bus\n(docs/07-australian-banking-and-reconciliation.md)"]
        HA["HA Custom Events (sharehouse_*)\n+ Companion App Actionable Notifications (<=3 Actions)"]
    end

    T1 & T2 & T3A & T3B --> TRIAGE
    MAN --> UNLOCK
    TRIAGE -->|"BANK_TRANSACTION_ALERT"| SPF
    SPF -->|"Trusted authserv-id PASS"| BUS
    SPF -->|"FAIL / Forwarded / Spoofed PayID"| HITL
    TRIAGE -->|"UTILITY_BILL"| DEDUP
    DEDUP -->|"New Attachment / Body"| HTML --> UNLOCK --> PDF
    PDF --> QR
    PDF -->|"<50 chars/page or Garbled CID"| OCR --> L3A
    QR -->|"Valid Checksum"| INV
    PDF -->|">=50 chars/page"| L3A
    L3A -->|"Miss / Layout Drift"| L3B
    L3B -->|"Unavailable / Invalid"| PII
    PII -->|"Zero Residual Leak"| L3C --> INV
    PII -->|"Leak or Exception: HARD ABORT"| HITL
    L3A & L3B --> INV
    INV -->|"Opted-in PASS & >=0.95 & 0 Anomalies"| LEDGER
    INV -->|"WARN / FAIL / Amended / New Vendor"| HITL
    HITL -->|"Admin Approved"| LEDGER
    INV & HITL & LEDGER --> HA
```

---

## 2. Multi-Channel Email Ingestion Architecture (F13)

### 2.1 Why Standard Web OAuth2 Fails Behind Home Assistant Ingress & LANs

Self-hosted Home Assistant Apps run on residential LANs (`http://homeassistant.local:8123` or RFC 1918 addresses like `http://192.168.1.50:8123`), with Supervisor proxying App UIs inside an `<iframe>` under `/api/hassio_ingress/<permanent-install-token>/` ([Home Assistant Ingress Guide](https://contributors.home-assistant.io/apps/guides/ingress/)). Three independent protocol and vendor constraints break naive web OAuth2 integrations:

1. **Iframe & Private Origin Blocking**: Both Google and Microsoft block interactive OAuth consent pages inside iframes (`X-Frame-Options: DENY` / CSP `frame-ancestors`), and Google Web OAuth rejects private RFC 1918 IP redirect URIs (`Error 400: invalid_request`), `.local` mDNS hostnames, and non-localhost HTTP URIs.
2. **Google Device Flow & OOB Exclusions**: Google deprecated Out-of-Band (`urn:ietf:wg:oauth:2.0:oob`) and explicitly excludes all Gmail scopes from Google OAuth 2.0 Device Flow ([Google Limited-Input Device Allowed Scopes](https://developers.google.com/identity/protocols/oauth2/limited-input-device#allowedscopes), updated 2026-11-19). Allowed Google Device Flow scopes are strictly limited to `openid`/`email`/`profile`, `drive.appdata`/`drive.file`, and `youtube`/`youtube.readonly`; requesting any Gmail scope returns `invalid_scope`.
3. **Google Restricted Scopes & Annual CASA Tier 2 Audit Cost**: Under Google's [Gmail API Scopes policy](https://developers.google.com/workspace/gmail/api/auth/scopes) (updated 2026-09-10), `https://mail.google.com/`, `gmail.readonly`, `gmail.modify`, and even **`gmail.metadata`** (headers/labels only, no bodies or attachments) are **Restricted Scopes** (`gmail.send` is Sensitive; `gmail.labels` is Non-sensitive). Distributing a single shared maintainer OAuth Client ID serving >100 users triggers Google Trust & Safety verification plus a **mandatory annual CASA Tier 2 security assessment** via an App Defense Alliance-empanelled assessor (**~$500–$4,500/year**, 2–6 weeks, annual recertification — [Google Restricted Scope Verification](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification), updated 2026-11-18). Shipping a shared public Gmail Client ID is therefore financially and operationally unviable for an open-source self-hosted Home Assistant App.

### 2.2 2025–2026 Email Provider Authentication Matrix

| Email Provider | IMAP/TLS (Port 993) Auth Status (2025–2026) | Recommended ShareHouse Channel | Operational Caveats |
|---|---|---|---|
| **Gmail** | **Supported via 16-char App Password** (requires 2-Step Verification; "Less Secure Apps" retired; [Google App Passwords](https://support.google.com/mail/answer/185833)). In **January 2025**, Google removed the account-wide IMAP toggle (IMAP is permanently enabled; per-label IMAP visibility remains configurable). | **Tier 1 (IMAP + App Password on Dedicated House Gmail)**; Tier 3B (BYO-GCP Gmail API) optional | Best privacy via dedicated house Gmail (e.g., `42maple.bills@gmail.com`) + per-label IMAP visibility scoping. |
| **Outlook.com / Hotmail / Live / Microsoft 365** | **Basic Auth & App Passwords RETIRED** for personal Outlook.com IMAP/POP (completed 2024); Exchange Online Basic Auth disabled Oct 2022; SMTP AUTH retirement ongoing. | **Tier 2 (Microsoft Graph Mail API via Device Code Flow)** | Setup wizard auto-detects `@outlook.com`/`@hotmail.com`/`@live.com` and steers directly to Microsoft Graph Device Code Flow (IMAP password auth fails unconditionally). |
| **Fastmail, iCloud Mail, Yahoo/AOL, Zoho** | **Supported via App-Specific Passwords** over TLS port 993 (mandatory when 2FA is active; standard account password fails). | **Tier 1 (IMAP + App Password)** | Fastmail provides clean dedicated aliases (`bills@house-domain.tld`) and server-side Sieve filters. |
| **Proton Mail** | **No direct cloud IMAP**. Requires paid Proton plan + local/LAN **Proton Mail Bridge** exposing localhost/LAN IMAP. | **Tier 1 (via local Proton Mail Bridge)** | Bridge must run on a LAN host or companion container with explicit TLS/STARTTLS certificate trust. |
| **Self-Hosted (Dovecot / Stalwart / Mailcow)** | **Native IMAP4rev1 / IMAP4rev2 + IDLE over TLS**. | **Tier 1 (IMAP + Dedicated House Account)** | Full household control over quotas, Sieve rules, and message retention. |

### 2.3 Tier 1 (Primary Default): Dedicated Share-House Mailbox via IMAP/TLS + App Password

#### Privacy Isolation, Plus-Addressing & Forwarding Rule Generator
- **Dedicated Address Pattern**: Onboarding guides the head tenant to create a dedicated house mailbox (e.g., `42maple.bills@gmail.com`) or alias (`bills@house-domain.tld`), ensuring ShareHouse physically cannot read any resident's personal correspondence.
- **Plus-Addressing Category Hints**: Utilities registered to `42maple.bills+elec@gmail.com`, `+water`, `+gas`, `+internet`, or `+bank` provide deterministic Stage 1 category hints via the `Delivered-To` / `X-Original-To` / `To` headers.
- **Built-In Forwarding Rule & Sieve Filter Generator**: When a utility account remains in an individual housemate's name (common in Australian leases), the ShareHouse UI outputs copy-paste filter recipes for Gmail, Outlook, Fastmail, and iCloud that forward **only** matching utility sender domains (e.g., `from:(originenergy.com.au OR agl.com.au OR sydneywater.com.au) -> forward to 42maple.bills@gmail.com`).

#### Watermark Tracking Protocol: `(account_id, mailbox, UIDVALIDITY, UID)` + `Message-ID`
Under **RFC 9051 §2.3.1.1** and **RFC 4549**, an IMAP `UID` is strictly unique only within the tuple `(mailbox, UIDVALIDITY)`. If a mail server rebuilds a mailbox or expunges/reuses UIDs, `UIDVALIDITY` increments. Real-world bug evidence in `paperless-ngx` Issues **#8939** and **#14603** proves that tracking `UID` alone causes silently missed bills whenever `UIDVALIDITY` resets.

```python
def compute_message_dedup_key(mailbox: str, meta: HeaderMeta) -> str:
    """Return SHA-256 of normalized Message-ID, or deterministic fallback if header is absent."""
    if meta.message_id and meta.message_id.strip():
        return sha256_norm(meta.message_id.strip())
    fallback = f"{mailbox}|{meta.internaldate}|{norm_str(meta.from_hdr)}|{norm_str(meta.subject)}|{meta.rfc822_size}"
    return sha256_norm(fallback)

async def sync_imap_mailbox(account: ImapAccount, mailbox: str) -> None:
    """RFC 9051 / RFC 4549 watermark-safe incremental IMAP synchronization."""
    state = await db.get_imap_watermark(account.id, mailbox)  # (uidvalidity, last_uid)
    # Use EXAMINE in read-only mode, or SELECT if post-processing folder moves are enabled
    resp = await imap.select(mailbox, readonly=account.read_only_mode)
    server_uidvalidity = resp.uidvalidity

    if state is not None and server_uidvalidity == state.uidvalidity:
        # Guard IMAP N:* quirk: UID SEARCH N:* always returns highest UID even if highest < N
        candidate_uids = await imap.uid_search(f"UID {state.last_uid + 1}:*")
        new_uids = sorted(uid for uid in candidate_uids if uid > state.last_uid)
        max_seen_uid = max(new_uids, default=state.last_uid)
        committed_uid = state.last_uid
    else:
        # UIDVALIDITY changed or first sync: invalidate UID cursor, deduplicate via Message-ID/fallback
        if state is not None:
            await audit_log.record("IMAP_UIDVALIDITY_CHANGED", account_id=account.id,
                                   old=state.uidvalidity, new=server_uidvalidity)
        all_uids = sorted(await imap.uid_search("ALL"))
        max_seen_uid = max(all_uids, default=0)
        new_uids = []
        for batch in chunked(all_uids, 100):
            metas = await imap.uid_fetch_headers(
                batch, ["MESSAGE-ID", "INTERNALDATE", "FROM", "SUBJECT", "RFC822.SIZE"]
            )
            for uid, meta in metas:
                dedup_hash = compute_message_dedup_key(mailbox, meta)
                if not await db.message_id_exists(account.id, dedup_hash):
                    new_uids.append(uid)
        # Advance contiguous watermark past already-known prefix before fetching new_uids
        committed_uid = max_seen_uid if not new_uids else max((u for u in all_uids if u < new_uids[0]), default=0)

    # Checkpoint watermark per contiguous completed UID so mid-batch failures never skip failed UIDs
    # and all-already-seen UIDVALIDITY rescans advance last_uid to max_seen_uid (zero redundant re-fetches).
    for uid in new_uids:
        raw_mime = await imap.uid_fetch_rfc822_peek(uid)  # BODY.PEEK[] preserves \Seen flag
        await pipeline.ingest_raw_email(account_id=account.id, mailbox=mailbox,
                                        uidvalidity=server_uidvalidity, uid=uid, raw_mime=raw_mime)
        committed_uid = max(committed_uid, uid)
        await db.upsert_imap_watermark(account.id, mailbox, server_uidvalidity, committed_uid)

    # Finalize watermark at max_seen_uid once all pending new_uids succeed (handles empty new_uids & trailing known UIDs)
    await db.upsert_imap_watermark(account.id, mailbox, server_uidvalidity, max(committed_uid, max_seen_uid))
```

#### Resilient IMAP IDLE Watchdog (RFC 2177) & Default Polling Mode
- **RFC 2177 §3 & Residential NAT Constraints**: Servers may drop idle connections after **30 minutes** (requiring clients to issue `DONE` and re-`IDLE` at least every **29 minutes**). In practice, residential NAT routers, stateful firewalls, and Gmail silently drop quiet TCP connections after **5–15 minutes** without TCP `FIN`, hanging naive `IDLE` loops indefinitely.
- **Recommended Default**: Because utility bill latency of 5 minutes is imperceptible and persistent sockets add complexity on HA Green / RPi 4, ShareHouse defaults to **5-minute polling** (configurable 2–15 minutes) with IMAP `IDLE` available as an opt-in toggle for near-real-time bank-alert email feeds (Westpac/NAB/St.George).
- **IDLE Watchdog Parameters (when enabled)**:
  - Socket keepalives: `SO_KEEPALIVE=1`, `TCP_KEEPIDLE=60`, `TCP_KEEPINTVL=30`, `TCP_KEEPCNT=3`.
  - Active refresh: send `DONE` and re-issue `IDLE` every **14 minutes** (comfortably inside both the 29-minute RFC ceiling and residential NAT timeouts).
  - Event wake-up: on untagged `* N EXISTS`, send `DONE`, execute `sync_imap_mailbox()`, and re-enter `IDLE`.
  - Silent drop / `BYE` recovery: reconnect with jittered exponential backoff (`5s → 15s → 45s → max 15m`) and immediately execute a **catch-up UID sync** to close any missed-push window.
- **Remote Mailbox Safety**: ShareHouse never hard-deletes emails from remote servers; supports multi-folder monitoring (`INBOX`, `Bills`, `BankAlerts`) in either read-only `EXAMINE` mode or post-processing label/folder move mode. Credentials live AES-256-GCM encrypted in `/data/vault.db`; repeated auth failures trigger backoff + a Home Assistant Repair/Persistent Notification for `admin` users.

### 2.4 Tier 2 (Primary for Outlook.com / Hotmail / Microsoft 365): Microsoft Graph Mail API + Device Code Flow

- **Solving HA Ingress OAuth2 via RFC 8628**: Microsoft Entra ID supports **OAuth 2.0 Device Authorization Grant (RFC 8628)** for personal Microsoft accounts (`consumers` or `common` authority, public client) with delegated **`Mail.Read`** + **`offline_access`** scopes ([Microsoft Graph Device Code Flow](https://learn.microsoft.com/en-us/powershell/microsoftgraph/authentication-commands); [Device Code Flow Guide](https://help.agiloft.com/space/HELP/128581641/Device+Code+Flow+for+Microsoft+Graph)).
  - Works on LAN-only / CGNAT / HA Ingress hosts with **zero public HTTPS redirect URI** and zero iframe OAuth conflicts.
  - ShareHouse displays an 8-character user code + `https://microsoft.com/devicelogin`; the user authorizes in a top-level browser tab on any phone/laptop while ShareHouse polls the token endpoint (respecting the **15-minute** device code timeout with one-click retry).
- **90-Day Sliding Refresh Token Lifecycle**: Per [Microsoft Entra Refresh Token Lifetimes](https://learn.microsoft.com/en-us/entra/identity-platform/refresh-tokens), default refresh token lifetime is a **90-day sliding window** for public/confidential clients; tokens rotate on use, so periodic polling keeps authentication alive indefinitely unless revoked or password-changed.
  - **Hard Anti-Pattern**: **NEVER use the Microsoft Entra SPA OAuth flow** for background polling — SPA refresh tokens expire after **24 hours**.
- **Incremental Folder Sync (`messages/delta`)**: Per [Microsoft Graph Mail Delta Query](https://learn.microsoft.com/en-us/graph/api/message-delta), ShareHouse polls `GET /me/mailFolders/{folderId}/messages/delta` (scoped to a dedicated `Bills` folder populated by an Outlook inbox rule or dedicated Outlook house account), paginating `@odata.nextLink` until `@odata.deltaLink` is returned and persisted per folder (delta cursors are strictly per-folder and cannot be shared across clients).
  - **`HTTP 410 Gone` (`syncStateNotFound`)**: Expired/corrupted delta cursor → clear stored `@odata.deltaLink`, perform full folder resync deduplicating via `internetMessageId` (RFC 5322 `Message-ID`), and commit the fresh `@odata.deltaLink`.
  - **`HTTP 429 Too Many Requests`**: Honor `Retry-After` strictly.
  - **`invalid_grant`**: Pause sync, emit HA Repair/Notification prompting Device Code re-authorization.

### 2.5 Tier 3 (Optional Power-User Channels & Always-On Manual Upload)

#### Tier 3A — Cloudflare Email Routing + Email Workers
Per [Cloudflare Email Routing & Email Workers documentation](https://developers.cloudflare.com/email-service) (verified Nov–Dec 2026):
- **Verified Quotas**: **Unlimited inbound routing** on Workers Free and Paid plans; up to **200 routing rules per domain** and **200 destination addresses per account**. Requires owning a custom domain on Cloudflare DNS (locks domain MX records).
- **25 MiB MIME Ceiling (~18 MiB Effective Raw Attachment Limit)**: Inbound MIME messages are capped at **25 MiB**. Because MIME Base64 encoding inflates binary PDFs by **~33–37%**, a 20 MB raw scanned PDF expands to ~27 MB and bounces! ShareHouse documents this ~18 MiB raw limit clearly in onboarding and provides always-on UI manual PDF upload (`ingress_stream: true`).
- **Two Supported Delivery Topologies**:
  1. **Outbound R2/KV Pull Queue (Recommended — Zero Inbound Exposure)**: Worker `email(message, env, ctx)` writes raw MIME (or parsed envelope + attachments) into Cloudflare R2/KV with a short auto-expiry TTL; ShareHouse polls outbound over HTTPS using a scoped API token stored in `/data/vault.db`. Works behind CGNAT/LAN with zero exposed ports.
  2. **HMAC-SHA256 Signed Push Webhook**: Worker streams MIME/JSON via `fetch()` POST to ShareHouse's webhook endpoint (requires public HTTPS reachability via Cloudflare Tunnel or Nabu Casa). Verified with constant-time `X-ShareHouse-Signature` HMAC-SHA256 + timestamp replay window (`±300s`). Error contract: invalid HMAC → `401 Unauthorized` + security `AuditEvent`; payload > 25 MiB → `413 Payload Too Large` + admin alert; duplicate `Message-ID` → `200 OK` idempotent no-op.

#### Tier 3B — BYO-GCP Gmail API (OAuth 2.0)
Strictly optional for users wanting label-scoped Gmail OAuth2 without App Passwords (and enhanced in Phase 2 by the optional HACS Companion Integration using HA's [OAuth2 `my.home-assistant.io/redirect/oauth`](https://contributors.home-assistant.io/core/integrations/oauth2/) flow):
- **Scopes** ([Gmail API Scopes](https://developers.google.com/workspace/gmail/api/auth/scopes)): Minimum scope for bill bodies & attachments is **`gmail.readonly`** (Restricted); **`gmail.modify`** (Restricted) is required only if applying a `ShareHouse/Processed` label. **`gmail.metadata`** is unsuitable because it is still Restricted while forbidding body and attachment downloads.
- **Six Mandatory Google OAuth Guardrails**:
  1. **7-Day Testing Mode Refresh Token Trap**: External GCP apps left in `Testing` status cap at 100 test users and expire every refresh token after **7 days** (`~604,800s` → silent `invalid_grant`). The setup wizard instructs users to publish as `In production` (unverified, under Google's documented *"Exceptions to verification requirements → Personal use"*, 100-user cap, one-time unverified-app click-through — [Google Restricted Scope Verification](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification)). On every token exchange, ShareHouse inspects `refresh_token_expires_in`: if `<= 604800`, it displays a red setup warning banner and schedules a **Day-5 HA notification** before silent expiry. *(Operational caveat: Google periodically tightens unverified restricted-scope publishing policies; Tier 1 IMAP + App Password remains the zero-maintenance default.)*
  2. **No Shared Maintainer Client ID (CASA Tier 2)**: Never ship a shared public Gmail Client ID (>100 users requires annual CASA Tier 2 audit ~$500–$4,500/yr).
  3. **50-Refresh-Token Cap**: Google enforces **50 live refresh tokens per user per `client_id`**; the 51st issuance silently revokes the oldest active token. ShareHouse strictly reuses stored refresh tokens and omits `prompt=consent` except during explicit reconnect after revocation/expiry.
  4. **Password-Change & 6-Month Inactivity Revocation**: Changing the Google account password automatically revokes all tokens holding Gmail scopes; 6 months of inactivity also expires refresh tokens. On `invalid_grant`, halt sync and emit an admin HA Repair/Notification.
  5. **Redirect URI Workarounds (No Device Flow)**: Because Google Device Flow rejects Gmail scopes and Web OAuth rejects LAN IPs / `.local` / Ingress paths, BYO-GCP uses either (a) public HTTPS callback (Nabu Casa / reverse proxy), (b) Desktop OAuth loopback (`http://127.0.0.1:<port>`) + PKCE / manual code copy, or (c) Phase 2 Companion Integration `my.home-assistant.io/redirect/oauth`.
  6. **Incremental Sync (`users.history.list`) & `base64url` Attachments**: Per [`users.history.list`](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.history/list) (updated 2026-04-15), pass `startHistoryId`, optional `labelId`, `historyTypes=messageAdded`, `maxResults` (default `100`, max `500`). History IDs increase chronologically with random gaps and typically remain valid ≥ 1 week (rarely only hours). On **`HTTP 404 Not Found`**, automatically execute a label-scoped `messages.list` full resync, deduplicate via `Message-ID`, and save the latest `historyId`. Honor `Retry-After` on `429`/`503`. Attachment payloads from `users.messages.attachments.get` use **`base64url`** (`-` and `_`, not standard `+`/`/`); Gmail incoming limit is 50 MB (outgoing 25 MB).

#### Tier 3C & 3D — Commercial Inbound Webhooks & Always-On Manual Upload
- **Postmark / Mailgun** (Documented commercial alternatives, not primary): Postmark (~$15/mo after dev tier; 10 MB outbound, 35 MB inbound JSON webhook; 7–365d cloud payload retention); Mailgun (~$15–$35/mo; 25 MB limit; webhook or `store()` polling). Both introduce recurring SaaS cost and third-party cloud payload retention.
- **Manual PDF / EML / Photo Upload (Always-On Universal Fallback)**: Drag-and-drop inside the Ingress UI (`:8099`), leveraging `ingress_stream: true` in [config.yaml](../specs/config.yaml) so multi-megabyte PDFs stream directly to disk/parser without buffering inside Supervisor RAM, plus optional local watch-folder ingestion. Feeds directly into Stage 2 of the exact same parsing pipeline.

### 2.6 Ingestion Channel Comparison Matrix

| Channel | Supported Providers | Auth Mechanism | Push vs Poll | Self-Hosted HA Setup Friction | Privacy Isolation | Critical Operational Constraints |
|---|---|---|---|---|---|---|
| **Tier 1: IMAP (Dedicated House Mailbox)** *(Primary Default)* | Gmail (2SV + App Pw), Fastmail, iCloud, Yahoo, Zoho, Dovecot/Stalwart, Proton (via Bridge) | TLS 993 + App Password (in `/data/vault.db`) | Poll (5m default) or IDLE (14m watchdog) | **Low** | **Highest** (dedicated mailbox receives only house bills) | Outlook.com retired Basic Auth; track `(account_id, mailbox, UIDVALIDITY, UID)` + `Message-ID`. |
| **Tier 2: Microsoft Graph Mail API** *(Outlook/M365 Primary)* | Outlook.com, Hotmail, Live, Microsoft 365 | OAuth 2.0 Device Code Flow (RFC 8628: `Mail.Read`, `offline_access`) | Poll `messages/delta` per folder | **Low–Medium** (works on LAN-only HA; zero redirect URI) | Medium–High (folder-scoped `Bills` rule or dedicated account) | 90-day sliding refresh token (never use 24h SPA flow); `410 Gone` triggers full folder resync. |
| **Tier 3A: Cloudflare Email Workers** | Any custom domain on Cloudflare DNS | R2/KV pull token or HMAC-SHA256 webhook | Outbound Poll (recommended) or Push Webhook | **Medium** (custom domain + Worker deploy) | **Highest** (dedicated `bills@house.tld`, zero history) | **25 MiB** MIME cap (~18 MiB raw PDF); 200 rules/domain; locks MX records. |
| **Tier 3B: BYO-GCP Gmail API** | Gmail, Google Workspace | OAuth 2.0 Auth Code + PKCE (NO Device Flow) | Poll `users.history.list` | **High** (GCP project + consent screen + callback) | Medium (`gmail.readonly` covers full mailbox; filter by `labelId`) | **7-day `Testing` trap**; CASA Tier 2 for public apps; 50-token cap; password revokes all tokens; `404` full resync. |
| **Tier 3C: Postmark / Mailgun** | Any custom domain | API key + HMAC/Basic Auth | Push Webhook / `store()` Poll | Medium + **$15–$35/mo** | **Highest** | Ongoing SaaS fee + third-party cloud payload retention. |
| **Tier 3D: Manual Upload** | Any paper/portal bill | HA Ingress `X-Remote-User-Id` (`admin`/`member`) | Interactive UI upload (`ingress_stream: true`) | **Zero** | **Highest** (100% local) | Manual user effort per bill; mandatory fallback for >18 MiB scans & portal-only bills. |

---

## 3. 4-Stage Cascading Bill Parsing Pipeline (F14)

### 3.1 Hardware Resource Budget & Permissive Library Policy

Target hardware baselines ([HA Green](https://www.home-assistant.io/green/), [Raspberry Pi Installation](https://www.home-assistant.io/installation/raspberrypi/)): **Home Assistant Green** (RK3566 4-core `aarch64`, 4 GB RAM, 32 GB eMMC) and **Raspberry Pi 4** (2–4 GB RAM, `aarch64`). Idle container RAM is capped at **≤ 120 MB** and peak single-document parsing/OCR RAM at **≤ 300 MB** (see [03-ha-addon-platform-architecture.md](./03-ha-addon-platform-architecture.md)).

| Component | Pipeline Role | License | ARM64 RAM / Latency | Architectural Decision & Verified Rationale |
|---|---|---|---|---|
| **`pdfplumber`** (`pdfminer.six`) | Native PDF text & table extraction | **MIT** | ~40–100 MB, <1s | **ADOPTED (Default)**. High accuracy on digital utility PDFs & tariff/GST tables; permissive MIT license. |
| **`pikepdf`** (QPDF C++) | In-memory encrypted PDF decryption | **MPL-2.0** | ~20–40 MB, <100 ms | **ADOPTED (Default)**. Unlocks RC4, AES-128, and AES-256 PDFs strictly in memory (`io.BytesIO`). |
| **`pypdfium2`** | PDF page → bitmap rasterization | **Apache-2.0 / BSD-3-Clause** | ~30–60 MB | **ADOPTED (Default)**. Used instead of excluded AGPL-3.0 `PyMuPDF` for bitmap rendering, avoiding copyleft license conflicts. |
| **`pypdf`** | Lightweight metadata/fallback | **BSD-3-Clause** | <30 MB | **OPTIONAL FALLBACK**. Pure Python; jumbles multi-column tables so `pdfplumber` remains primary. |
| **`pyzbar` / `zxing-cpp`** | Payment QR decoding (EPC QR / Swiss QR-bill) | **MIT / Apache-2.0** | <20 MB, <50 ms | **ADOPTED (Default)**. 100% deterministic extraction with IBAN mod-97 & QRR recursive mod-10 verification. |
| **`Tesseract 5`** | Built-in CPU OCR fallback | **Apache-2.0** | ~50–150 MB, ~0.36 s/page | **ADOPTED (Default OCR)**. Strictly single-threaded (`OMP_THREAD_LIMIT=1`), ≤ 300 DPI (200 DPI on 2 GB Pi). Koncile 2026 benchmark: 66/72 invoice amounts recovered. |
| **`RapidOCR` (ONNX Runtime)** | Optional neural OCR (`RapidAI/RapidOCR`, PP-OCRv4/v5) | **Apache-2.0** | ~200–400 MB | **OPTIONAL TOGGLE (4 GB+ hosts only)**. Native ARM64 ONNX wheels, zero PaddlePaddle dependency; disabled on 2 GB Pi 4. |
| **`PyMuPDF` (`fitz`)** | PDF text + bitmap render | **GNU AGPL-3.0** / Commercial | Low | **EXPLICITLY EXCLUDED**. AGPL-3.0 copyleft conflicts with permissive MIT/Apache-2.0 Add-on distribution. |
| **`Docling` (IBM)** | AI layout/table PDF→Markdown | **MIT** | Multi-GB spikes | **EXPLICITLY EXCLUDED inside Pi container**. GitHub issues `#2145`, `#2877`, and `docling-serve#366` document multi-GB RAM spikes/leaks; viable only as optional remote LAN service. |
| **`PaddleOCR` (full)** | Neural OCR (PaddlePaddle) | **Apache-2.0** | >1.5 GB image, ~10 s/core | **EXPLICITLY EXCLUDED**. Massive image, high RAM, and documented ARM64/Pi 5 segfaults (`PaddleOCR#16279`). |
| **Multi-threaded 600 DPI OCR** | High-DPI parallel OCR | N/A | ~1.5 GB / thread | **EXPLICITLY EXCLUDED**. Guaranteed OOM crash on 2–4 GB HA devices (`paperless-ngx#768`). |

### 3.2 Stage 1 — Triage, Anti-Spoofing Gate & Transport/Content Deduplication

1. **Five Terminal Triage Classifications**:
   - `UTILITY_BILL`: Matches a configured vendor domain, whitelisted housemate forwarder, plus-address hint, or bill PDF/subject rules → enters Stage 1 Layers 1–3A Dedup and Stage 2.
   - `BANK_TRANSACTION_ALERT`: Matches a bank alert sender pattern (Westpac, NAB, St.George) or payment notification heuristic → enters the Bank-Alert Anti-Spoofing Gate.
   - `IGNORE_NON_BILL`: Promotional/newsletter/unrelated email → discard body and attachments immediately; persist **only** the `(account_id, mailbox, uidvalidity, uid, message_id_hash)` watermark plus header-only troubleshooting metadata (zero PII or body retention).
   - `DUPLICATE_SKIP`: Matched by Stage 1 Layer 1, 2, or 3A exact deduplication (or Stage 4 Layer 3B semantic deduplication) → idempotent no-op.
   - `QUARANTINE_UNKNOWN_SENDER`: Unrecognized external sender or unverified forwarder → held in admin triage queue without auto-parsing.
2. **Marketing & Newsletter Rejection with Vendor Whitelist Override**:
   - Evaluates `List-Unsubscribe`, `List-Unsubscribe-Post`, `Precedence: bulk|list`, `Auto-Submitted`, and promotional subject patterns (e.g., `exclude_subject_patterns` in [vendor-template-example.yaml](../specs/vendor-template-example.yaml)).
   - **Whitelist Override Rule**: Never reject an email from a configured utility domain or whitelisted housemate forwarder solely on `List-Unsubscribe`, because Australian energy and telco retailers routinely attach `List-Unsubscribe` headers to legitimate tax invoices.
3. **Attachment MIME Magic-Byte Validation**:
   - Inspects leading magic bytes (`%PDF-`, PNG `\x89PNG`, JPEG `\xFF\xD8\xFF`) rather than trusting `Content-Type` or filename extension; enforces configurable per-attachment and total upload byte caps (`max_upload_mb`, default 25 MB) to protect `tmpfs`.
4. **Bank-Alert Email Anti-Spoofing Gate (RFC 8601 / RFC 7489 / Contract #3 Alignment)**:
   - Rampant Australian bank phishing ([Australian Cyber Security Magazine](https://australiancybersecuritymagazine.com.au/fake-bank-scam-emails-flood-aussie-inboxes/)) makes naive alert-email parsing an account-spoofing risk. Every `BANK_TRANSACTION_ALERT` email must pass **all four** cryptographic and structural checks:
     1. **Single Validated `From:` Header & Exact Bank Domain Allowlist (RFC 5322 §3.6.2)**: Reject any message containing multiple `From:` headers (a classic header-spoofing vector). The sole `From:` address domain must match the verified official sending domain allowlist of the supported bank (e.g., Westpac, NAB, St.George).
     2. **Trusted Receiving MTA `authserv-id` Selection (RFC 8601 §5)**: Inspect **only the topmost `Authentication-Results` header whose `authserv-id` matches the household mailbox provider's configured trusted receiving MTA** (e.g., `mx.google.com` for Gmail, `spf.protection.outlook.com` for Outlook/M365, `fastmail.com` for Fastmail, or self-hosted Dovecot/Rspamd hostname). Lower or untrusted `Authentication-Results` headers (which an attacker can inject before transit) are **strictly ignored**.
     3. **Cryptographic Pass + Domain Alignment (RFC 7489)**: The trusted `Authentication-Results` header must verify **`spf=pass` AND `dkim=pass` AND `dmarc=pass`**, AND both DKIM **`header.d=`** and DMARC **`header.from=`** must align with the allowlisted bank domain (preventing an attacker from passing SPF/DKIM/DMARC on their own domain while spoofing a bank display name).
     4. **Direct-Delivery Requirement (Non-Forwarded)**: Auto-forwarding Westpac/NAB/St.George alert emails from a personal inbox breaks SPF (and frequently breaks DKIM via footer/header rewriting). Bank alert emails MUST be configured for **direct delivery** to the dedicated house mailbox to attain `trust_level: "verified_dkim_email"`.
   - **PayID Anti-Scam Hard Rule**: Per [Australian Payments Plus PayID FAQs](https://www.auspayplus.com.au/solutions/payid-faqs), **PayID never sends emails directly**. Any email claiming to originate from "PayID" is unconditionally rejected from automated processing and quarantined as spoofed phishing (`trust_level: "unverified_quarantine"`).
   - **Routing Outcome**:
     - Pass all four checks → parse via deterministic bank-alert template and emit a [BankTransactionEvent](../specs/bank-transaction-event.schema.json) that unconditionally sets `source_adapter: "email_alert"`, `trust_level: "verified_dkim_email"`, `status: "PENDING_TENTATIVE"`, `settled_at: null` *(mandatory per M4 `specs/bank-transaction-event.schema.json` Invariant I3)*, `visibility_scope: "PRIVATE_QUARANTINE"` by default on `MIXED_PERSONAL` or unattributed accounts *(DB-trigger enforced in `specs/schema.sql`, while `DEDICATED_HOUSE` accounts may emit `"SHARED_HOUSE"` per Invariant I2b until upgraded within `±3 days` by an `authoritative_api`/`authoritative_file` event or explicitly confirmed via reconciliation — see [07-australian-banking-and-reconciliation.md](./07-australian-banking-and-reconciliation.md))*, and populates `email_auth: {sender_domain, spf: "pass", dkim: "pass", dmarc: "pass", dkim_domain, message_id}` *(optional on minimal 21-field Contract #3 payloads, and strictly schema-enforced by M4 Invariant I8 to require `spf/dkim/dmarc == "pass"` whenever present on `verified_dkim_email`)*.
     - Fail any check (including forwarded payment confirmation emails from housemates) → **never** auto-mark a bill or resident share as paid; quarantine to HITL as `trust_level: "unverified_quarantine"` (`unverified_proof`) with an explicit anti-spoofing warning banner.
5. **Stage 1 Deduplication (Layers 1, 2 & 3A — Pre-Extraction)**:
   - **Layer 1 (Transport Cursor)**: `(account_id, mailbox, uidvalidity, uid)` (IMAP), `historyId`/`messageId` (Gmail), or `@odata.deltaLink`/`id` (Microsoft Graph).
   - **Layer 2 (RFC 5322 `Message-ID` + Header Fallback)**: `SHA-256(normalized_message_id)` scoped per `account_id` (falling back deterministically to `SHA-256(mailbox|internaldate|from|subject|rfc822_size)` when `Message-ID` is absent) — guarantees zero duplicate ingestion across IMAP `UIDVALIDITY` resets, Gmail `HTTP 404` resyncs, and Graph `HTTP 410` resyncs.
   - **Layer 3A (Attachment / Body Content Hash)**: `SHA-256` of raw PDF attachment bytes (or normalized body text for HTML-only bills) — silently deduplicates identical PDFs forwarded by two different housemates before running Stage 2 PDF/OCR extraction.
   - *(Note: **Layer 3B — Semantic Deduplication & Amended-Bill Linking** executes in **Stage 4** (§3.5) immediately after Stage 3 produces structured `vendor_id`, `invoice_number`, `[period_start, period_end]`, and `total_amount_due_cents`.)*

### 3.3 Stage 2 — Normalization, Decryption, Native Extraction, QR & Serialized OCR

1. **HTML Sanitization & Forwarded-Chain Unwrapping**:
   - Strips `<script>`, `<style>`, `<iframe>`, `1×1` remote tracking pixels, and marketing footers via `beautifulsoup4` / `bleach` / `html2text`.
   - **Zero External Network Fetch Rule**: The sanitizer never fetches remote image, font, or CSS URLs (prevents SSRF and read-receipt tracking).
   - **Charset Recovery**: Legacy encodings (`windows-1252`, `iso-8859-1`) normalize to UTF-8 via `charset-normalizer` with automatic fallback to the `text/plain` MIME part.
   - **Forwarded-Chain Unwrapping**: Strips `Fwd:`/`FW:` prefixes, parses inline forward headers (`---------- Forwarded message ---------`, `From: ... Sent: ...`) and nested `message/rfc822` parts to recover the true original utility `From:`, `Date:`, and subject while recording `forwarded_by_resident_id` as ingestion provenance.
2. **In-Memory Encrypted PDF Unlock (`pikepdf`, MPL-2.0)**:
   - Opens encrypted PDFs (RC4, AES-128, AES-256) strictly in memory (`io.BytesIO`) — decrypted PDF bytes are **never** written to `/tmp` or `/data`.
   - On `pikepdf.PasswordError`, tries decrypted candidate passwords from `/data/vault.db` in deterministic order: (a) vendor-specific saved passwords, (b) household common password candidates (postcode, `DDMMYYYY` DOB, account holder surname).
   - If all candidates fail: never drops the email or crashes the worker; creates a HITL task (`"Password Required for <Vendor> Bill"`, `validation_status: "FAIL"`) so an authorized user in Ingress UI can supply the password and optionally save it encrypted in `/data/vault.db`. Password values are never logged.
3. **Native PDF Text & Table Extraction (`pdfplumber`, MIT)**:
   - Extracts page-ordered layout text, word bounding boxes, and structured tariff/GST tables (`line_items`).
   - Normalizes Unicode non-breaking spaces (`\u00a0`, `\u202f`) to ASCII space (`0x20`) prior to Stage 3A linear-time regex matching (`normalize_nbsp: true` in [vendor-template-example.yaml](../specs/vendor-template-example.yaml)) so PDF typography never breaks token boundaries or negation lookbehinds.
   - Computes character density (`chars_per_page`) and garbled-CID glyph ratio (`/uniXXXX` or non-printable character ratio).
   - **Fast-Path Exit**: >90% of digital utility PDFs achieve `chars_per_page >= 50` with clean Unicode text and bypass OCR completely (~40–100 MB RAM, <1s).
4. **Deterministic Payment QR Code Decoder (`pyzbar` / `zxing-cpp`)**:
   - Scans embedded images or rendered bitmaps (<20 MB RAM, <50 ms) for standardized payment QR payloads:
     - **EPC QR / GiroCode (EPC069-12 v3.1)**: 12-line payload ≤ 331 bytes containing BIC, recipient name, IBAN (verified via ISO 13616 / ISO 7064 **Mod-97-10**), exact EUR amount, and ISO 11649 `RF` structured or unstructured remittance reference (`epc_qr_ref`).
     - **Swiss QR-bill (SPS 2.0)**: Validates QR-IBAN (positions 5–9 in `30000–31999`), reference type (`QRR`/`SCOR`/`NON`), recursive **mod-10** QRR check digit (`qrr_ref`), and accepts `CHF 0.00` statements marked `"do not use for payment"` as valid `$0.00` notifications.
   - Valid QR decoding sets `extraction_tier: "qr_deterministic"` (`confidence_score: 1.0` for verified payment fields); checksum failures reject the QR payload and fall back to text extraction.
5. **Serialized 1-Thread Local OCR Fallback (`pypdfium2` + `Tesseract 5` + Optional `RapidOCR`)**:
   - Triggered solely when `chars_per_page < 50`, garbled CID fonts are detected, or a user uploads a smartphone photo of a paper receipt.
   - Rasterizes PDF pages via **`pypdfium2` (Apache-2.0)** and preprocesses (deskew, contrast, binarization via `Pillow`).
   - **Mandatory RPi 4 / HA Green OOM Guardrails**:
     - Global **`asyncio.Semaphore(1)`** shared with heavy PDF generation so OCR and ReportLab rendering never execute concurrently.
     - **`OMP_THREAD_LIMIT=1`** on Tesseract 5 (~50–150 MB RAM, ~0.36 s/page).
     - **Adaptive DPI Cap**: **≤ 300 DPI** default; automatically capped at **200 DPI** when container/host available RAM is ≤ 2.5 GB (2 GB Pi 4).
     - **Page Cap**: OCR first **3 pages** by default (summary, due date, totals, BPAY/QR blocks), with an explicit `"OCR Remaining Pages"` button in the HITL UI.
     - **Hard Timeout**: **60 seconds** per document.
   - **Optional `RapidOCR` (ONNX Runtime)** toggle: Enabled only on 4 GB+ hosts (~200–400 MB RAM) for degraded smartphone receipt photos.
   - Mean OCR word confidence `< 0.70` emits anomaly `OCR_LOW_CONFIDENCE` and forces `NEEDS_REVIEW`.

### 3.4 Stage 3 — 3-Tier Pluggable Structured Extraction Cascade

Every tier produces a typed **`ExtractedBill`** JSON payload strictly conforming to [bill-extraction.schema.json](../specs/bill-extraction.schema.json) (JSON Schema Draft 2020-12 / Pydantic v2, supporting optional per-line `allocation_mode`/`assigned_resident_ids` for itemized receipts and optional `fx_metadata`), with all monetary fields parsed strictly through exact decimal-to-integer minor-unit conversion (`*_cents`, zero IEEE 754 floats):

1. **Tier 3A — Compiled YAML Vendor Templates (`extraction_tier: "template"`)**:
   - Authored in human-readable YAML (reference specification: [vendor-template-example.yaml](../specs/vendor-template-example.yaml)) and compiled once at startup into in-memory Python `re.Pattern` objects (zero `pdftotext` subprocess overhead, **< 10 ms**, **~5 MB RAM**, **$0**, 100% offline).
   - Matches vendor via domain/DKIM allowlist, NMI/MIRN/BPAY Biller Code, and PDF content keyword hits (ensuring forwarded PDFs still match!). Extracts core fields, `CR`-suffixed credit balances, `pdfplumber` supply-vs-usage line items, and payment method directives (`payto`, `direct_debit`, `autopay`, `manual`) guarded by fixed-width pre-phrase negation lookbehinds (`"No AutoPay scheduled"`, `"No Direct Debit scheduled"`, `"not enrolled in AutoPay"`).
   - **Self-Healing Layout Drift**: If a vendor redesigns its PDF and required fields fail regex or Stage 4 accounting invariants, the pipeline automatically cascades to Tier 3B → Tier 3C (if opted in) → HITL Review Queue, and can propose a template update from admin corrections.
2. **Tier 3B — Optional Local LAN LLM (`extraction_tier: "local_llm"`)**:
   - Calls a user-configured external LAN **Ollama** or **`llama.cpp`** endpoint over HTTP (kept strictly *outside* the HA App container to respect HA Green / RPi 4 RAM limits).
   - Passes [bill-extraction.schema.json](../specs/bill-extraction.schema.json) directly to Ollama's native JSON Schema constrained decoding (`format` parameter — [Ollama Structured Outputs](https://docs.ollama.com/capabilities/structured-outputs)).
   - Zero external data egress, $0 cost, effective with 3B–8B quantized models on an 8 GB+ LAN host.
   - **Retry Guardrail**: On JSON Schema / Pydantic validation failure, retries **once** with the exact validation error feedback; if still invalid, preserves partial fields and routes to HITL (`validation_status: "FAIL"`) — unvalidated LLM JSON never enters the ledger.
3. **Tier 3C — Optional Opt-In Cloud LLM API (`extraction_tier: "cloud_llm"`)**:
   - **Strictly disabled by default** (requires explicit `admin` opt-in). Supports OpenAI, Anthropic, and Gemini structured JSON outputs as well as Zero-Data-Retention (ZDR) endpoints (Amazon Bedrock, Fireworks, DeepInfra, Baseten).
   - **Verified Data Retention Disclosure (Nov 2026)**: Paid OpenAI, Anthropic, and Gemini API tiers do not train models on API inputs by default, **but retain abuse-monitoring logs for up to 30 days**; true ZDR is enterprise/sales-gated on OpenAI and Anthropic; **free-tier Gemini AI Studio prompts may be used to improve models** (the setup UI displays a prominent warning if a free-tier key/endpoint is configured).
   - **Hard Gate & Derived Redacted-Wire Schema**: Every outbound Cloud LLM request MUST pass through the **Fail-Closed Local Reversible PII Redaction Gateway (F16)** (§4) before opening any outbound TLS connection. Because strict [bill-extraction.schema.json](../specs/bill-extraction.schema.json) regexes (e.g., `^\d{2,20}$` on `bpay_crn`) would block constrained decoding of redacted tokens, Tier 3C sends the **Derived Redacted-Wire JSON Schema** (§4.2.1) accepting per-request nonce tokens (`[BPAY_CRN_1_<nonce>]`, `[BSB_1_<nonce>]`, `[ACCT_1_<nonce>]`, `[NMI_1_<nonce>]`, `[MIRN_1_<nonce>]`, `[IBAN_1_<nonce>]`). Returned JSON is re-hydrated strictly in RAM on the allowlisted fields and **then** validated against strict [bill-extraction.schema.json](../specs/bill-extraction.schema.json) + Pydantic v2 `StrictInt` + `datetime.date` before entering Stage 4.

### 3.5 Stage 4 — Semantic Deduplication, Validation Invariants, Anomaly Detection, HITL & HA Events

#### Strict Runtime Schema, Type & Calendar Gate (Post-Rehydration)
Before evaluating business invariants, Stage 4 validates every re-hydrated `ExtractedBill` payload against:
1. Canonical [bill-extraction.schema.json](../specs/bill-extraction.schema.json) (`Draft202012Validator` with `FormatChecker()`), enforcing `usage` `oneOf` completeness and `payment_refs` `if`/`then` co-dependencies (`bpay_crn` ↔ `bpay_crn_type` + `bpay_biller_code`, `payid_type` ↔ `payid_value`, `bsb` → `account_number`).
2. **Pydantic v2 `StrictInt` & `datetime.date` Enforcement**: Because JSON Schema `type: "integer"` accepts whole floats such as `123.0` and requires an explicit `FormatChecker` for calendar bounds, Stage 4 deserializes all `*_cents` fields with Pydantic v2 `StrictInt` (rejecting any `float`, including `123.0`) and all ISO date fields with Python `datetime.date.fromisoformat()` (unconditionally rejecting impossible calendar dates like `2026-02-30`).

#### Layer 3B — Post-Extraction Semantic Deduplication & Amended-Bill Linking
Executed here in Stage 4 once structured `(vendor_id, invoice_number, period_start, period_end, total_amount_due_cents, new_charges_cents, previous_balance_cents, adjustments_credits_cents)` are extracted:
1. **Exact Semantic Duplicate**: Match on `(vendor_id, normalized_invoice_number_or_period, total_amount_due_cents)` → `DUPLICATE_SKIP` (catches re-rendered PDFs with different timestamps/hashes representing the exact same statement).
2. **Overdue Reminder / Late-Fee Exclusion (Never Misclassified as Amended Bill)**: If a new statement for the same vendor has `new_charges_cents == 0`, `previous_balance_cents == prior_bill.total_amount_due_cents`, and `adjustments_credits_cents > 0` (late fee / overdue notice), it is **explicitly excluded** from amended-bill reversal! Instead, it routes to HITL as an arrears/late-fee notice (`ARREARS_CARRIED_OVER`, posting only the incremental late fee to `5120` per [06-financial-ledger-and-splitting-engine.md](./06-financial-ledger-and-splitting-engine.md) §3.3) without voiding the valid prior invoice.
3. **Amended / Corrected Bill Linking (`AMENDED_BILL_DETECTED`)**: Otherwise, if the incoming bill matches a prior posted bill via **(a)** explicit `supersedes_invoice_number`, **(b)** shared base invoice number (e.g., `INV-1001-R` vs `INV-1001`) with a different `total_amount_due_cents`, or **(c)** a **brand-new invoice number** covering the exact same `(vendor_id, period_start, period_end)` with `new_charges_cents != 0` and a different `total_amount_due_cents`, Stage 4 sets `supersedes_bill_id`, emits `AMENDED_BILL_DETECTED`, and forces HITL review so approval atomically posts a reversing `BILL_REVERSAL` + replacement `BILL_POST` ([06-financial-ledger-and-splitting-engine.md](./06-financial-ledger-and-splitting-engine.md) §7.1).

#### Deterministic Validation Invariants
1. **Invariant 1 — Balance Identity (Contract #2)**:
   $$\text{previous\_balance\_cents} - \text{payments\_received\_cents} + \text{new\_charges\_cents} + \text{adjustments\_credits\_cents} == \text{total\_amount\_due\_cents}$$
   - `0` cents difference → `PASS`.
   - `±1` cent discrepancy → `WARN` (`ACCOUNTING_INVARIANT_MISMATCH`, routed to HITL).
   - `> 1` cent discrepancy → `FAIL` (`ACCOUNTING_INVARIANT_MISMATCH`, hard block on auto-approve).
2. **Invariant 2 — Splittable Principal Isolation (Anti-Arrears Double-Counting)**:
   - Default splittable principal is strictly `new_charges_cents + adjustments_credits_cents` — **never** `total_amount_due_cents` when `previous_balance_cents > 0`.
   - Cross-checks `previous_balance_cents - payments_received_cents > 0` against ledger `2010:<vendor_id>` prior-bill status: if the prior bill was already marked `PAID` in ShareHouse, emits `PAYMENT_NOT_CREDITED` (`severity: "error"`) + high-priority `sharehouse_arrears_detected` event (`payment_not_credited_alert: true`).
3. **Invariant 3 — Australian 10% GST vs GST-Free Rule (Pure Integer Arithmetic)**:
   - Explicitly permits **`tax_cents == 0`** for GST-free AU categories (`water`, `council_rates`) — never applies a global `tax == total / 11` check.
   - For taxable AU categories (`electricity`, `gas`, `internet`, etc.) when `taxable_new_charges_cents > 0` (excluding GST-free line items such as AU government Energy Bill Relief rebates where `gst_applicable is False` and solar FiT credits), verifies strictly in integers (zero IEEE 754 floats):
     $$\left|\,\text{tax\_cents} \times 11 - \text{taxable\_new\_charges\_cents}\,\right| \le 22$$
     *(equivalent to `±2` cents tolerance on `taxable_new_charges_cents / 11`)*; mismatch emits `TAX_RATE_MISMATCH` (`WARN`).
4. **Invariant 4 — Chronology & Currency Sanity**:
   - **Period Presence**: Either both `period_start` and `period_end` are non-null (periodic bill), or both are `null` (one-off non-periodic bill). One null and one non-null fails with `MISSING_PERIOD_DATES` (`FAIL`).
   - **Period & Due Chronology**: When periodic, `period_end >= period_start` with **`0 <= (period_end - period_start).days <= 370`** (equivalently `1 <= (period_end - period_start).days + 1 <= 371` inclusive billing days, supporting valid 1-day periods where `period_start == period_end`). When `due_date` is non-null, `due_date >= issue_date` (`due_date: null` is permitted for `$0.00` statements and credit notes). Violations fail with `DATE_CHRONOLOGY_ERROR` (`FAIL`).
   - `currency` matches house ISO 4217 default (foreign currencies flagged `WARN` for FX review).
5. **Invariant 5 — Negative Credit Notes & `$0.00` Statements**:
   - Negative totals (e.g., `-$45.20 CR` solar feed-in credit) and `$0.00` statements (including Swiss QR-bill `CHF 0.00` `"do not use for payment"`) are valid (`ZERO_OR_CREDIT_BILL`), never rejected by naive `amount > 0` checks.
6. **Invariant 6 — Payment & Utility Reference Integrity**:
   - BPAY `bpay_biller_code`: `^\d{3,10}$` (typically 4–6 digits per AusPayPlus); `bpay_crn`: `^\d{2,20}$` (spaces stripped, check digit validated where defined).
   - `nmi` / `mirn_dpi`: `^[A-Z0-9]{10,11}$`, cross-checked against configured property supply ID.
   - `iban`: ISO 13616 format + ISO 7064 Mod-97-10 checksum; `qrr_ref`: 27 numeric digits + recursive mod-10 check digit.

#### Anomaly Detection Rules
All 14 anomaly codes align verbatim with `anomalies[].code` in [bill-extraction.schema.json](../specs/bill-extraction.schema.json):
- `ACCOUNTING_INVARIANT_MISMATCH`: Balance equation discrepancy (`±1` cent `WARN`, `> 1` cent `FAIL`).
- `TAX_RATE_MISMATCH`: Pure-integer GST check `abs(tax_cents * 11 - taxable_new_charges_cents) > 22`.
- `MISSING_PERIOD_DATES`: Exactly one of `period_start` / `period_end` is null.
- `DATE_CHRONOLOGY_ERROR`: `due_date < issue_date`, `period_end < period_start`, or `(period_end - period_start).days > 370`.
- `ZERO_OR_CREDIT_BILL`: `total_amount_due_cents <= 0` (solar FiT credit note or `$0.00` notification statement).
- `AMOUNT_SPIKE` (`>= 1.8×` rolling 6-bill median for same `(vendor_id, category)`; `>= 2.0×` highlights potential water leak, faulty appliance, or estimated-to-actual catch-up).
- `AMOUNT_DROP` (`<= 0.3×` rolling 6-bill median while `> 0` — possible partial period or unparsed tariff line).
- `ESTIMATED_METER_READ` (`meter_read_type == "estimated"` — advises submitting a self-read before any scheduled move-out).
- `ARREARS_CARRIED_OVER` / `PAYMENT_NOT_CREDITED` (`previous_balance_cents > 0`).
- `OVERLAPPING_PERIOD` / `AMENDED_BILL_DETECTED` (overlapping `[period_start, period_end]` or superseded invoice detected by Stage 4 Layer 3B).
- `VARIABLE_CRN_CHANGED` (extracted `bpay_crn` differs from prior bill for same vendor — expected if `bpay_crn_type == "variable"`, high-attention review if `fixed`).
- `OCR_LOW_CONFIDENCE` (mean OCR confidence `< 0.70`).

#### Composite Confidence Scoring & Configurable Auto-Approve Gate
- Composite `confidence_score` (`0.0–1.0`): starts from extraction tier base (`qr_deterministic: 1.0`, `template: 1.0`, `local_llm`/`cloud_llm`: minimum critical-field confidence), deducts structured penalties (see [vendor-template-example.yaml](../specs/vendor-template-example.yaml): `-0.15` OCR fallback, `-0.15` per `WARN` hook, `-0.05` missing NMI/usage), caps OCR `< 0.70` at `0.69`, and caps any `FAIL` invariant at `<= 0.40`.
- **Auto-Approve Policy (Strictly Opt-In Per Vendor, OFF by Default)**: A bill auto-transitions `DRAFT → APPROVED` **only** if all 5 conditions hold:
  1. Known trusted vendor with `vendor.auto_approve_enabled == true` and `>= 1` prior human-approved bill.
  2. `validation_status == "PASS"`.
  3. Zero anomaly flags (`len(anomalies) == 0`, `previous_balance_cents <= 0`, `total_amount_due_cents > 0`, `is_credit_note == false`, `supersedes_invoice_number is None`, `meter_read_type != "estimated"`).
  4. `confidence_score >= vendor.auto_approve_threshold` (default `0.95`).
  5. `extraction_tier` in vendor's allowed auto-approve tiers (default `["qr_deterministic", "template"]`).
- All other bills enter the **HITL Review Queue** (`status = NEEDS_REVIEW`) in Ingress UI (`:8099`) with side-by-side PDF preview, discrepancy highlights, and editable fields; every edit/approval appends a before/after JSON diff to `audit_events` bound to `X-Remote-User-Id` (`admin` role required for approval). Unreviewed bills approaching `due_date - 3 days` escalate via `sharehouse_bill_due`.

#### Home Assistant Custom Events & Actionable Notifications (Contract #5)
Fired via `POST http://supervisor/core/api/events/<event_type>` using `Authorization: Bearer ${SUPERVISOR_TOKEN}`:

| Custom HA Event | Trigger Condition | Canonical Payload Fields |
|---|---|---|
| `sharehouse_bill_received` | Stage 3 extraction completed | `bill_id`, `vendor_name`, `category`, `new_charges_cents`, `total_amount_due_cents`, `currency`, `due_date`, `extraction_tier`, `confidence_score` |
| `sharehouse_bill_needs_review` | Routed to HITL (`WARN`, `FAIL`, new vendor, PDF unlock needed, or auto-approve off) | `bill_id`, `vendor_name`, `reason_codes[]`, `validation_status`, `confidence_score`, `due_date` |
| `sharehouse_bill_approved` | Human-approved (`admin`) or opted-in auto-approved | `bill_id`, `vendor_name`, `category`, `splittable_principal_cents`, `due_date`, `approved_by_user_id`, `auto_approved` |
| `sharehouse_bill_due` | Upcoming/overdue reminder (e.g., `due_date - 3 days` or overdue) | `bill_id`, `vendor_name`, `days_until_due`, `unpaid_amount_cents`, `due_date`, `status` |
| `sharehouse_arrears_detected` | `previous_balance_cents - payments_received_cents > 0` | `bill_id`, `vendor_name`, `currency`, `previous_balance_cents`, `payments_received_cents`, `overdue_carryover_cents`, `ledger_unpaid_vendor_cents`, `discrepancy_cents`, `new_charges_cents`, `total_amount_due_cents`, `prior_bill_marked_paid`, `payment_not_credited_alert`, `severity` |

- **Companion App Actionable Notifications** ([HA Companion Actionable Notifications](https://companion.home-assistant.io/docs/notifications/actionable-notifications/)):
  - Action ID format strictly **`SH_<DOMAIN>_<ENTITY_ID>_<ACTION>`** (max **3 actions** per notification for Android hard limit; iOS supports ~10):
    - Review alert: `SH_BILL_<id>_APPROVE`, `URI` (`"Open Review"`, deep-link `uri: /sharehouse/bills/review/<id>`), `SH_BILL_<id>_DISMISS`.
    - Payment reminder: `SH_BILL_<id>_MARK_PAID`, `URI` (`"View PDF"`, deep-link `uri: /sharehouse/bills/<id>`), `SH_BILL_<id>_DISPUTE`.
  - WebSocket listener (`ws://supervisor/core/websocket` subscribing to `mobile_app_notification_action`) **must verify `event.context.user_id`** against the ShareHouse RBAC table (`admin` required for `APPROVE`; matching `member` for `MARK_PAID`/`DISPUTE`).
  - **iOS Reliability Guardrail** (`home-assistant/iOS#6266`, [GitHub Issue #6266](https://github.com/home-assistant/iOS/issues/6266)): Because iOS can cancel background notification webhooks (`NSURLErrorDomain -999`) with zero retry, all pending bills remain visible in the Ingress HITL Pending Queue until confirmed server-side, and every action handler is strictly idempotent.

---

## 4. Fail-Closed Local Reversible PII Redaction Gateway (F16)

### 4.1 Why a Deterministic Hybrid Gateway Beats Presidio + spaCy on ARM64

In June 2026, Microsoft Presidio transitioned out of Microsoft to `data-privacy-stack/presidio`. Running Presidio with spaCy NER (`en_core_web_lg` ~560 MB+ RAM) exceeds ShareHouse's **≤ 300 MB peak RAM** budget on HA Green and 2–4 GB Raspberry Pi 4 hosts, while still exhibiting probabilistic false negatives on unusual surnames or local Australian street formats.

Because ShareHouse already holds the authoritative resident directory, aliases, property address, and house bank details inside `/data/sharehouse.db`, a **Deterministic Hybrid Gateway** (Household DB Entity Dictionary + Checksum-Validated Regex Detectors) runs in **< 5 ms**, adds **~0 MB extra RAM**, and achieves **100% deterministic recall** on household PII.

### 4.2 Redaction Layers, Ephemeral Nonce Tokens & Normalization Rules

Every outbound Tier 3C Cloud LLM call mints a fresh **per-request CSPRNG 6-hex nonce** (`nonce = secrets.token_hex(3)`, e.g., `9a3f1c`). Before substituting any text, the gateway checks that `f"_{nonce}]"` does not already appear anywhere in the raw bill text (rotating `nonce` on collision), eliminating adversarial static-token collision / prompt-injection attacks.

| Layer | Data Source / Detector & Hardening Rules | Ephemeral Nonce Token | Re-Hydrated into `ExtractedBill`? |
|---|---|---|---|
| **Layer A: Household DB Dictionary** | Current & former resident `full_name`, `aliases`/`nicknames`, apostrophe/hyphen/initial variants (`O'Brien`/`OBrien`/`C. O'Brien`), and possessive `'s`. **Common-Word Stopword Guard**: Standalone single-word first/last names appearing in the utility/calendar stopword set (`jan`–`dec`, `january`–`december`, `power`, `energy`, `water`, `gas`, `bill`, `rate`, `peak`, `credit`, `charge`, `usage`, `supply`, `due`, `total`, `gst`, `tax`) are **never** replaced blindly across the body — they match only as part of a full name (`May Power`) or on context-anchored header/salutation lines (`Account Holder:`, `Dear `, `Customer Name:`, `Attention:`, `Billed To:`), preventing `"15 May 2026"` or `"Peak Power Usage"` corruption. | `[RESIDENT_1_<nonce>]`, `[RESIDENT_2_<nonce>]`, ... | **Never** (billing person names are not required in `ExtractedBill`) |
| **Layer A: Household DB Dictionary** | **AU-Normalized Property Address**: Canonicalizes unit prefixes (`Unit 4, 42` ↔ `4/42` ↔ `U4/42` ↔ `Apt 4, 42` ↔ `Flat 4, 42`), AU street-type abbreviations (`Street`/`St`, `Road`/`Rd`, `Avenue`/`Ave`, `Drive`/`Dr`, `Parade`/`Pde`, `Crescent`/`Cres`, `Court`/`Ct`, `Place`/`Pl`, `Lane`/`Ln`, `Terrace`/`Tce`, `Highway`/`Hwy`, `Boulevard`/`Blvd`), case/punctuation, and multi-line matching across street number + street name + suburb/state/postcode. | `[HOUSE_ADDRESS_<nonce>]` | **Never** |
| **Layer A: Household DB Dictionary** | Resident & landlord emails, phone numbers, PayIDs, and saved house BSB (`\d{3}[- ]?\d{3}`) & account numbers (`4–16` digits, space-normalized) | `[EMAIL_1_<nonce>]`, `[PHONE_1_<nonce>]`, `[PAYID_1_<nonce>]`, `[BSB_1_<nonce>]`, `[ACCT_1_<nonce>]` | Allowlist only (`payment_refs.{bsb, account_number, payid_value}`) |
| **Layer B: Checksum & Pattern Detectors** | ISO 13616 IBAN + ISO 7064 Mod-97-10 checksum | `[IBAN_1_<nonce>]` | Allowlist only (`payment_refs.iban`) |
| **Layer B: Checksum & Pattern Detectors** | **Separate** AU 6-digit BSB (`\d{3}[- ]?\d{3}`, matching `"062-000"`, `"062 000"`, `"062000"`) and context-anchored **`4–16` digit** account number (allowing internal space groups like `"1234 5678"` before normalizing to `^\d{4,16}$`) | **`[BSB_1_<nonce>]`** and **`[ACCT_1_<nonce>]`** *(strictly separate fields)* | Allowlist only (`payment_refs.bsb`, `payment_refs.account_number`) |
| **Layer B: Checksum & Pattern Detectors** | BPAY CRN (`2–20` digits anchored to `CRN`/`BPAY Ref`/`Biller Code` block) — *BPAY Biller Code is public non-PII vendor metadata and stays unmasked to aid vendor identification* | `[BPAY_CRN_1_<nonce>]` | Allowlist only (`payment_refs.bpay_crn`) |
| **Layer B: Checksum & Pattern Detectors** | Utility supply/account IDs: NMI (`10–11` chars), MIRN/DPI (`10–11` chars), Customer Account Number | `[NMI_1_<nonce>]`, `[MIRN_1_<nonce>]`, `[ACCOUNT_NUM_1_<nonce>]` | Allowlist only (`utility_identifiers.{nmi, mirn_dpi, account_ref}`) |
| **Layer B: Checksum & Pattern Detectors** | Payment cards (13–19 digits passing Luhn checksum) | `[CARD_1_<nonce>]` | **Never** |
| **Layer B: Checksum & Pattern Detectors** | Generic RFC email addresses & AU/E.164 phone numbers (`04xx`, `+61`) | `[EMAIL_n_<nonce>]`, `[PHONE_n_<nonce>]` | Allowlist only if `payment_refs.payid_value` |

#### 4.2.1 Derived Redacted-Wire JSON Schema (Tier 3C Structured Outputs Compatibility)
Because Cloud LLM Structured Outputs enforce JSON Schema regexes **during token decoding**, sending strict [bill-extraction.schema.json](../specs/bill-extraction.schema.json) directly would mathematically prevent the LLM from emitting redacted tokens (e.g., `[BPAY_CRN_1_9a3f1c]` fails `^\d{2,20}$`).

For Tier 3C calls ONLY, the gateway deterministically derives an ephemeral **Redacted-Wire JSON Schema** (`build_redacted_wire_schema(strict_schema, nonce)`) by widening `pattern` on the 8 redactable string fields while keeping all numeric, date, enum, `usage`, `payment_refs` `allOf` co-dependencies, and `additionalProperties: false` constraints intact:

| Schema Field | Strict Pattern (`bill-extraction.schema.json`) | Derived Redacted-Wire Pattern (with 6-hex `nonce`) |
|---|---|---|
| `payment_refs.bpay_crn` | `^\d{2,20}$` | `^(\[BPAY_CRN_\d+_[a-f0-9]{6}\]|\d{2,20})$` |
| `payment_refs.bsb` | `^\d{3}-?\d{3}$` | `^(\[BSB_\d+_[a-f0-9]{6}\]|\d{3}-?\d{3})$` |
| `payment_refs.account_number` | `^\d{4,16}$` | `^(\[ACCT_\d+_[a-f0-9]{6}\]|\d{4,16})$` |
| `payment_refs.iban` | `^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$` | `^(\[IBAN_\d+_[a-f0-9]{6}\]|[A-Z]{2}\d{2}[A-Z0-9]{11,30})$` |
| `payment_refs.payid_value` | `minLength: 3, maxLength: 256` | `^(\[(?:PAYID|EMAIL|PHONE)_\d+_[a-f0-9]{6}\]|.{3,256})$` |
| `utility_identifiers.nmi` | `^[A-Z0-9]{10,11}$` | `^(\[NMI_\d+_[a-f0-9]{6}\]|[A-Z0-9]{10,11})$` |
| `utility_identifiers.mirn_dpi` | `^[A-Z0-9]{10,11}$` | `^(\[MIRN_\d+_[a-f0-9]{6}\]|[A-Z0-9]{10,11})$` |
| `utility_identifiers.account_ref` | `minLength: 1, maxLength: 64` | `^(\[ACCOUNT_NUM_\d+_[a-f0-9]{6}\]|.{1,64})$` |

*(For the specific outbound request, `[a-f0-9]{6}` may be pinned to the exact request `nonce` such as `9a3f1c`.)* Immediately upon receiving the Cloud LLM response, ShareHouse performs **Strict-Allowlist Local Re-Hydration** (substituting nonce tokens ONLY inside `payment_refs.*` and `utility_identifiers.*` — **NEVER** inside `notes`, `vendor_name`, or `line_items`), zeroes the RAM token map, and runs **full strict validation** against [bill-extraction.schema.json](../specs/bill-extraction.schema.json) + Pydantic v2 `StrictInt` + `datetime.date`.

### 4.3 Ephemeral Tokenization, Residual Leak Scan & Fail-Closed Abort Flow

```mermaid
sequenceDiagram
    autonumber
    participant S2 as Stage 2 Text/Tables
    participant DB as /data/sharehouse.db
    participant GW as PII Redaction Gateway (RAM Only)
    participant SCAN as Independent Residual Leak Scanner
    participant LLM as Opt-In Cloud LLM (HTTPS)
    participant S4 as Stage 4 Strict Validator / HITL

    S2->>GW: Raw bill text (Template + Local LLM missed)
    GW->>DB: Fetch household names, normalized address, phones, emails, BSBs, accounts
    GW->>GW: Mint CSPRNG 6-hex nonce (check collision) + apply Layer A/B -> RAM token map
    GW->>SCAN: Pass redacted_text + household_secrets_set
    alt Any Residual Match OR Gateway Exception
        SCAN-->>GW: LEAK_DETECTED -> HARD ABORT (Zero TLS connection opened)
        GW->>DB: Insert sanitized AuditEvent (PII_REDACTION_ABORT, zero raw PII)
        GW-->>S4: Route to HITL Review Queue (NEEDS_REVIEW)
    else Zero Residual Leaks Confirmed
        SCAN-->>GW: CLEAN_FOR_EGRESS
        GW->>LLM: Send redacted_text + Derived Redacted-Wire JSON Schema
        LLM-->>GW: Redacted JSON ([BPAY_CRN_1_9a3f1c], [BSB_1_9a3f1c], [ACCT_1_9a3f1c], [NMI_1_9a3f1c])
        GW->>GW: Re-hydrate ONLY allowlisted payment_refs.* & utility_identifiers.* from RAM map
        GW->>GW: Zero/discard RAM token map immediately
        GW-->>S4: Re-hydrated JSON -> Strict bill-extraction.schema.json + Pydantic StrictInt + date validation
    end
```

- **Fail-Closed Guarantees**:
  1. The reversible token map (`dict[str, str]`) and per-request CSPRNG `nonce` exist strictly in request-scoped Python memory and are **never** written to SQLite, `/tmp`, or debug logs.
  2. Before opening any outbound TLS socket, an independent residual leak scanner verifies zero normalized matches against household names (subject to stopword/context rules), AU-normalized street address components, resident emails/phones, Luhn-valid cards, space/hyphen BSBs, or Mod-97-valid IBANs. Any match or exception triggers a **HARD ABORT**, logs a sanitized `PII_REDACTION_ABORT` `AuditEvent` (recording only `bill_id` and `matched_rule_type`), and routes cleanly to HITL.
  3. **Strict Re-Hydration Allowlist**: Only `payment_refs.{bpay_crn, bsb, account_number, payid_value, iban}` and `utility_identifiers.{nmi, mirn_dpi, account_ref}` are ever re-hydrated. Any token echoed by the LLM inside `notes`, `vendor_name`, or `line_items` is never expanded (preventing prompt-injection PII exfiltration into UI notes).
  4. Outbound Cloud LLM telemetry logs strictly `request_id`, `provider`, `model`, `prompt_tokens`, `completion_tokens`, `latency_ms`, and `schema_valid` — never prompts or responses.
  5. **Raw Artifact Retention Minimization**: `/data/attachments/` obeys a house-configurable TTL (`0 days` parse-and-delete, `90 days`, `1 year`, or `7 years` Australian tax/tenancy retention) enforced by a daily scheduled purge job that logs every purge to `audit_events`. Under `0 days`, attachments remain in RAM (or ephemeral HITL staging purged immediately upon bill approval).

---

## 5. Australian Utility Specifics & Banking Reconciliation Handoff (F15 & Contract #3)

### 5.1 Australian Utility Identifiers, GST Rules & Payment Rails

| AU Concept | Authoritative Specification | `ExtractedBill` Field ([bill-extraction.schema.json](../specs/bill-extraction.schema.json)) | Parser & Validation Rule |
|---|---|---|---|
| **BPAY Biller Code** | Numeric-only, **3–10 digits** (typically **4–6 digits**; [AusPayPlus BPAY](https://www.auspayplus.com.au/solutions/bpay), [NAB BPAY User Guide](https://www.nab.com.au/content/dam/nabrwd/documents/guides/payment-and-merchants/bpay-user-guide.pdf)) | `payment_refs.bpay_biller_code` | Canonical regex `^\d{3,10}$` (accurate per AusPayPlus; semantically aligned with M4's `bank-transaction-event.schema.json` `^[0-9]{3,10}$`); deterministic vendor lookup key. |
| **BPAY CRN** | Numeric-only, **2–20 digits** (typically 9–10 digits), embedding mandatory check digit (`MOD10V01` / `MOD10V05`) | `payment_refs.bpay_crn`, `payment_refs.bpay_crn_type` (`fixed` \| `variable`) | Always extract fresh per invoice anchored to the BPAY block (strip spaces, validate `^\d{2,20}$`); emit `bpay_crn_type` only when `bpay_crn` is present (`allOf` `if`/`then` enforced in schema). Most utilities use a **Fixed CRN**, while councils/strata and select utilities issue a **Variable CRN** per invoice — flag unexpected changes (`VARIABLE_CRN_CHANGED`). |
| **NMI (Electricity)** | NEM National Metering Identifier: **10 uppercase alphanumeric chars** + optional **11th checksum digit**; persists across retailer switches | `utility_identifiers.nmi` | Regex `^[A-Z0-9]{10,11}$`. **Embedded-Network Apartment Handling**: Strata embedded networks lack an individual NMI and fall back to `utility_identifiers.account_ref`. |
| **MIRN / DPI (Gas)** | MIRN (VIC/QLD/SA/WA) / DPI (NSW/ACT): **10 chars** + optional **11th checksum digit** | `utility_identifiers.mirn_dpi` | Regex `^[A-Z0-9]{10,11}$`. |
| **10% GST vs GST-Free** | Electricity, gas, internet, insurance, streaming are quoted **GST-inclusive** (`GST = Taxable Total / 11`). Residential **water/sewerage** (e.g., Sydney Water, Yarra Valley Water) and **council rates** are **GST-free (`0%`)**. Residential solar feed-in tariffs and AU Energy Bill Relief rebates are GST-free. | `tax_cents` (`int64 >= 0`), `tax_rate_bps` (`1000` or `0`) | Permit `tax_cents == 0` for GST-free categories; verify pure-integer `abs(tax_cents * 11 - taxable_new_charges_cents) <= 22` only on taxable subtotals. |
| **Meter Read Type** | `actual` vs `estimated` vs `not_applicable` | `meter_read_type` | Estimated reads emit `ESTIMATED_METER_READ` and warn before scheduled move-outs so residents submit a self-read and avoid post-move-out Q2 catch-up disputes. |
| **AU Payment Rails & Methods** | Manual BPAY/PayID/BSB vs BECS Direct Debit vs NPP PayTo (AusPayNet removed the fixed 2030 BECS shutdown date, so BECS & PayTo coexist — [PayTo vs Direct Debit](https://qualyhq.com/blog/payto-vs-direct-debit-tuition-payments-australia/), [PayTo Guide](https://blog.orbitremit.com/what-is-payto-australia-guide/)) | `payment_method` (`manual` \| `autopay` \| `direct_debit` \| `payto`), `payment_refs.{bsb, account_number, payid_type, payid_value}` (`payid_type`: `email` \| `phone` \| `abn` \| `org_id`) | Non-manual bills credit the configured payer or match outgoing House Bank debits instead of prompting duplicate payment. Schema enforces `bsb` → `account_number` and `payid_type` ↔ `payid_value`. |
| **NPP / Osko Structured Memos** | ISO 20022 supports up to **280 characters** (vs **18 chars** on legacy BECS; [AusPayPlus Osko](https://www.auspayplus.com.au/solutions/osko), [Stripe AU NPP Guide](https://stripe.com/resources/more/what-is-the-npp)) | Remittance tag (e.g., `SH-2026-04-ELEC`) | Preserved verbatim in `BankTransactionEvent.description` & `osko_reference` for M4 payment matching. |

### 5.2 Bank-Transaction Alert Email Feed & Contract #3 `BankTransactionEvent` Bus Handoff

- **Australian Bank Alert Coverage**: **Westpac**, **NAB**, and **St.George** offer reliable instant transaction alert emails and daily balance emails ([Skwad Westpac](https://skwad.app/bank-alerts/westpac), [Skwad NAB](https://skwad.app/bank-alerts/nab), [Skwad St.George](https://skwad.app/bank-alerts/st-george-bank)), plugging directly into Stage 1 at **$0 cost** and zero banking credentials. By contrast, **CommBank, ANZ, Macquarie, ING, and Up** deliver real-time alerts primarily via mobile push (handled by M4's Up Bank API, CDR bridges, and Android/iOS push hooks in [07-australian-banking-and-reconciliation.md](./07-australian-banking-and-reconciliation.md)).
- **Handoff Mechanics**:
  1. Directly delivered, verified bank-alert emails (single `From:`, topmost trusted `authserv-id` `Authentication-Results` with domain-aligned `spf=pass`, `dkim=pass`, `dmarc=pass`, exact bank domain allowlist) emit a Contract #3 [BankTransactionEvent](../specs/bank-transaction-event.schema.json) unconditionally setting `source_adapter: "email_alert"`, `trust_level: "verified_dkim_email"`, `status: "PENDING_TENTATIVE"`, `settled_at: null` *(M4 Invariant I3)*, `visibility_scope: "PRIVATE_QUARANTINE"` by default on `MIXED_PERSONAL` or unattributed accounts *(DB-trigger enforced in `specs/schema.sql`, while `DEDICATED_HOUSE` accounts may emit `"SHARED_HOUSE"` per Invariant I2b until upgraded within `±3 days` by an `authoritative_api`/`authoritative_file` event or confirmed via reconciliation)*, and `email_auth: {sender_domain, spf: "pass", dkim: "pass", dmarc: "pass", dkim_domain, message_id}` *(always populated by Stage 1; optional on minimal 21-field Contract #3 wire payloads, and strictly schema-enforced by M4 Invariant I8 to require `spf/dkim/dmarc == "pass"` whenever present on `verified_dkim_email`)*.
  2. **±3-Day Cross-Source Deduplication Upgrade**: When an authoritative feed (`up_api`, `banksync`, `redbark`, `pocketsmith`, `simplefin`, `ofx_import`, `csv_import` — `trust_level: "authoritative_api" | "authoritative_file"`) arrives within **±3 days** matching `(account_id, direction, amount_cents, ref_similarity)`, the reconciliation engine upgrades the tentative `email_alert` record to `SETTLED` without double-posting or double-crediting.
  3. **Outgoing Utility Bill Auto-Settlement**: When an outgoing `debit` `BankTransactionEvent` matches an `APPROVED` `ExtractedBill` on `(bpay_biller_code, bpay_crn, amount_cents)` or `(biller_name/direct_debit_ref, amount_cents, due_date window)`, the bill transitions to `PAID` with linked `bank_tx_event_id` rather than creating a duplicate expense.

---

## 6. Exhaustive Edge-Case & Failure-Mode Matrix

| # | Domain | Failure Mode / Scenario | Deterministic System Behavior |
|---|---|---|---|
| 1 | Gmail OAuth | BYO-GCP OAuth app left in `Testing` publishing mode | Refresh token dies in **7 days** (`invalid_grant`). Detect `refresh_token_expires_in <= 604800`, display setup warning to publish as `In production` (Personal Use exception), emit Day-5 HA alert. |
| 2 | Gmail OAuth | User changes Google account password | Google revokes all tokens holding Gmail scopes. Catch `invalid_grant`, pause polling, emit admin HA Repair/Notification. |
| 3 | Gmail OAuth | Repeated re-auth (>50 times) | Google **50 live refresh token cap per user per `client_id`** silently revokes oldest token on 51st auth. Reuse tokens; omit `prompt=consent` unless revoked/expired. |
| 4 | Gmail OAuth on HA | User tries Google Device Flow or registers `http://192.168.x.x:8123/api/hassio_ingress/...` | Device Flow returns `invalid_scope` (Gmail excluded); Web OAuth rejects private IP/`.local`/Ingress paths (`Error 400`). Steer to Tier 1 IMAP, loopback/public HTTPS, or Phase 2 `my.home-assistant.io/redirect/oauth`. |
| 5 | Gmail `historyId` | App offline 10 days (or rare Gmail history purge after hours) | `users.history.list` returns `HTTP 404`. Catch `404` → full label-scoped `messages.list` resync + `Message-ID` dedup → save latest `historyId`. |
| 6 | IMAP `UIDVALIDITY` | Server rebuilds mailbox or reuses UIDs after expunge (or headerless `Message-ID`) | Tracking `UID` alone skips new bills (`paperless-ngx#8939/#14603`). Track `(account_id, mailbox, UIDVALIDITY, UID)`; on change, rescan using `Message-ID` (or deterministic `mailbox\|internaldate\|from\|subject\|size` fallback) dedup and advance `last_uid` to `max_seen_uid` via contiguous per-UID checkpoints so zero messages are re-fetched. |
| 7 | IMAP IDLE | NAT router or Gmail silently drops idle TCP socket in 5–15 min | Use TCP keepalives + active `DONE`/re-`IDLE` every **14 min** (< RFC 2177 29m limit) + catch-up UID sync on reconnect; default to 5-min polling. |
| 8 | Outlook.com IMAP | User enters `@outlook.com`/`@hotmail.com`/`@live.com` password in IMAP | Fails unconditionally (Basic Auth retired 2024). UI auto-detects domain and routes to Tier 2 Microsoft Graph Device Code Flow. |
| 9 | Graph Delta | Expired/corrupted `@odata.deltaLink` | `messages/delta` returns `HTTP 410 Gone` (`syncStateNotFound`). Clear delta cursor, run full folder resync + `internetMessageId` dedup. Never use 24h SPA flow. |
| 10 | Cloudflare Workers | 20 MB raw scanned PDF emailed to custom domain | Base64 inflates 20 MB → ~27 MB, exceeding **25 MiB** MIME cap (~18 MiB raw limit) and bouncing. Document ceiling; use UI manual upload (`ingress_stream: true`). |
| 11 | Carried-Over Arrears | `Previous: $180`, `Payments: $0`, `New: $240`, `Total Due: $420` | Split strictly `new_charges_cents + adjustments_credits_cents` (`$240`), never `$420`. Emit `sharehouse_arrears_detected`; fire `PAYMENT_NOT_CREDITED` if prior bill was already marked `PAID`. |
| 12 | Estimated → Actual | Q1 `$120` (`estimated`), Q2 `$410` (`actual`, 3.4× spike) after move-out | Tag `meter_read_type`; alert before move-out for self-read; flag Q2 `AMOUNT_SPIKE` (`>= 1.8×`) to HITL for fair catch-up handling. |
| 13 | Amended Invoice vs Overdue Reminder | `"Amended Tax Invoice #1001-R"` (`$265`) replaces `$300`, vs overdue reminder adding `$15` late fee (`new_charges == 0`) | Stage 4 Layer 3B links amended bills (same base invoice, `supersedes_invoice_number`, or same `(vendor_id, period_start, period_end)`) for atomic `BILL_REVERSAL` + `BILL_POST`, while explicitly excluding overdue reminders (`new_charges_cents == 0`, `previous_balance_cents == prior_total`, `adjustments_credits_cents > 0`). |
| 14 | Credit / `$0.00` Bill | Solar export credit `-$45.20 CR` or Swiss QR `CHF 0.00` `"do not use for payment"` | Negative bills distribute credit symmetrically; `$0.00` statements log as `PAID_ZERO` audit notifications rather than failing `amount > 0`. |
| 15 | Encrypted PDF | AES-256 PDF locked with postcode or `DDMMYYYY` DOB | `pikepdf` unlocks in memory (`io.BytesIO`) via `/data/vault.db` candidates; if all fail, creates HITL `"Unlock PDF"` task without crashing or logging passwords. |
| 16 | Forwarded Email | Housemate forwards utility bill from personal Gmail | Stage 1 recognizes whitelisted forwarder; Stage 2 unwraps forwarded headers and matches PDF keywords; records `forwarded_by_resident_id`. |
| 17 | Autopay / Direct Debit | Internet bill auto-debited from Bob's card (`payment_method: autopay`) | Credits `paid_by` (Bob) upon approval/debit match so housemates reimburse Bob rather than paying vendor twice. |
| 18 | Large Scan on 2 GB Pi | 12-page 300 DPI scanned utility packet | Global `Semaphore(1)`, `OMP_THREAD_LIMIT=1`, 200 DPI auto-cap on 2 GB host, 3-page default cap, 60s timeout prevent OOM. |
| 19 | Email + Bank Debit | Email bill (`$210.50` AGL) + bank debit (`-$210.50` AGL) | Reconciliation transitions `APPROVED` bill to `PAID` with linked `bank_tx_event_id` instead of posting a duplicate expense. |
| 20 | AU Variable CRN | Council rates / strata changes BPAY CRN every invoice | Extract `bpay_crn` fresh on every bill; never reuse cached CRN; emit `VARIABLE_CRN_CHANGED` to HITL. |
| 21 | AU GST-Free Bill | Sydney Water (`$194.60`, `GST: $0.00`) | Allow `tax_cents == 0` for `water` and `council_rates`; never fail naive `gst == total / 11`. |
| 22 | Spoofed / Forwarded Bank or PayID Email | Phishing `"PayID Payment Received: $450"`, attacker-injected `Authentication-Results`, multiple `From:`, or forwarded alert | Reject from auto-reconciliation (PayID never emails directly; require single `From:`, topmost trusted `authserv-id` per RFC 8601, domain-aligned `header.d=`/`header.from=`, direct delivery); quarantine to HITL as `unverified_quarantine`. |
| 23 | Email Alert + Bank API | Instant Osko `email_alert` (`$112.50`) followed by Up API / OFX record | Unified `BankTransactionEvent` deduplicator matches within `±3 days` on `(account_id, direction, amount_cents, ref_similarity)` and upgrades to `SETTLED` without double-crediting. |
| 24 | iOS Notification Drop | iOS cancels background webhook (`NSURLErrorDomain -999`, `iOS#6266`) | Bill remains in Ingress HITL queue; `SH_BILL_<id>_<ACTION>` handlers are strictly idempotent and verify `event.context.user_id`. |

---

## 7. Cross-Document Traceability & Verified Source Registry

### 7.1 Related ShareHouse Architecture Documents
- Executive Overview: [README.md](../README.md) · Product Vision & Roadmap: [01-research-and-product-vision.md](./01-research-and-product-vision.md) · Personas & HITL UX: [02-user-personas-ux-and-governance.md](./02-user-personas-ux-and-governance.md)
- HA App Platform & Hardware Budgets: [03-ha-addon-platform-architecture.md](./03-ha-addon-platform-architecture.md) · Security, Vault & RBAC: [04-security-privacy-and-auth.md](./04-security-privacy-and-auth.md)
- Financial Ledger & Splitting Engine: [06-financial-ledger-and-splitting-engine.md](./06-financial-ledger-and-splitting-engine.md) · Australian Banking & Reconciliation: [07-australian-banking-and-reconciliation.md](./07-australian-banking-and-reconciliation.md)
- Canonical DB Schema & OpenAPI Contracts: [08-data-model-and-api-contracts.md](./08-data-model-and-api-contracts.md) · Implementation Roadmap & Testing: [09-implementation-roadmap-and-testing-plan.md](./09-implementation-roadmap-and-testing-plan.md)
- Machine-Readable Specs: [bill-extraction.schema.json](../specs/bill-extraction.schema.json) · [vendor-template-example.yaml](../specs/vendor-template-example.yaml) · [bank-transaction-event.schema.json](../specs/bank-transaction-event.schema.json) · [config.yaml](../specs/config.yaml) · [schema.sql](../specs/schema.sql) · [openapi.yaml](../specs/openapi.yaml)

### 7.2 Authoritative External Citations & Standards
1. **Email Protocols & RFCs**: RFC 2177 (§3 IMAP4 IDLE 29-minute re-issue), RFC 9051 (§2.3.1.1 `UIDVALIDITY` + `UID`), RFC 4549, RFC 5322 (`Message-ID`, §3.6.2 single `From:`), RFC 2045–2049 (MIME), RFC 7489 (DMARC domain alignment), RFC 8601 (§5 `Authentication-Results` trusted `authserv-id`), RFC 8628 (OAuth 2.0 Device Authorization Grant); `paperless-ngx` Issues `#8939` & `#14603`.
2. **Google Gmail & OAuth2**: [Gmail App Passwords](https://support.google.com/mail/answer/185833) · [Gmail API Scopes](https://developers.google.com/workspace/gmail/api/auth/scopes) · [Restricted Scope Verification & CASA Tier 2](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification) · [OAuth Production Readiness Overview](https://developers.google.com/identity/protocols/oauth2/production-readiness/overview) · [Limited-Input Device Flow Allowed Scopes](https://developers.google.com/identity/protocols/oauth2/limited-input-device#allowedscopes) · [Gmail `users.history.list`](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.history/list).
3. **Microsoft Entra & Graph**: [Entra Refresh Token Lifetimes](https://learn.microsoft.com/en-us/entra/identity-platform/refresh-tokens) · [Graph Mail Delta Query](https://learn.microsoft.com/en-us/graph/api/message-delta) · [Graph Device Code Authentication](https://learn.microsoft.com/en-us/powershell/microsoftgraph/authentication-commands) · [Device Code Flow Walkthrough](https://help.agiloft.com/space/HELP/128581641/Device+Code+Flow+for+Microsoft+Graph).
4. **Cloudflare Email Routing**: [Cloudflare Email Service & Workers](https://developers.cloudflare.com/email-service).
5. **Document Parsing, QR & Structured Outputs**: [Ollama Structured Outputs](https://docs.ollama.com/capabilities/structured-outputs) · EPC069-12 v3.1 · Swiss Payment Standards (SPS 2.0) · ISO 11649 · ISO 4217 · `paperless-ngx#768` · `PaddleOCR#16279` · `Docling` `#2145`/`#2877`/`docling-serve#366` · `RapidAI/RapidOCR` · `data-privacy-stack/presidio`.
6. **Home Assistant Platform & Security**: [HA Ingress Guide](https://contributors.home-assistant.io/apps/guides/ingress/) · [HA App Security Guide](https://contributors.home-assistant.io/apps/guides/security/) · [HA Securing Docs](https://www.home-assistant.io/docs/configuration/securing/) · [HA Core OAuth2](https://contributors.home-assistant.io/core/integrations/oauth2/) · [HA Companion Actionable Notifications](https://companion.home-assistant.io/docs/notifications/actionable-notifications/) · [iOS Background Notification Drop (`home-assistant/iOS#6266`)](https://github.com/home-assistant/iOS/issues/6266) · [HA Green](https://www.home-assistant.io/green/) · [HA Raspberry Pi](https://www.home-assistant.io/installation/raspberrypi/).
7. **Australian Payment Rails & Bank Alerts**: [AusPayPlus BPAY](https://www.auspayplus.com.au/solutions/bpay) · [NAB BPAY User Guide](https://www.nab.com.au/content/dam/nabrwd/documents/guides/payment-and-merchants/bpay-user-guide.pdf) · [AusPayPlus PayID FAQs](https://www.auspayplus.com.au/solutions/payid-faqs) · [AusPayPlus Osko](https://www.auspayplus.com.au/solutions/osko) · [AusPayPlus NPP](https://www.auspayplus.com.au/solutions/npp) · [Stripe AU NPP Guide](https://stripe.com/resources/more/what-is-the-npp) · [PayTo Guide](https://blog.orbitremit.com/what-is-payto-australia-guide/) · [PayTo vs Direct Debit](https://qualyhq.com/blog/payto-vs-direct-debit-tuition-payments-australia/) · [Skwad Westpac Alerts](https://skwad.app/bank-alerts/westpac) · [Skwad NAB Alerts](https://skwad.app/bank-alerts/nab) · [Skwad St.George Alerts](https://skwad.app/bank-alerts/st-george-bank) · [ACSM Bank Scam Email Report](https://australiancybersecuritymagazine.com.au/fake-bank-scam-emails-flood-aussie-inboxes/).
