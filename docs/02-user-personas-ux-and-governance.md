# 02 — User Personas, Anti-Surveillance Governance, Household Ops & UX Architecture

> **Milestone**: M1 — Product Vision, Research & UX Governance · **Features Covered**: F03 (Personas & Low-Tech Adoption Path), F04 (Anti-Surveillance & Interpersonal Trust Model), F05 (Peer Chore Rotation, Consumables & Tenancy Ops), F06 (UI/UX IA, Wireframes & HA Frontend Mechanics) · **App Slug**: `sharehouse`
> **Related Docs**: [README.md](../README.md) · [01 — Research & Product Vision](01-research-and-product-vision.md) · [03 — HA App Platform Architecture](03-ha-addon-platform-architecture.md) · [04 — Security, Privacy & Auth](04-security-privacy-and-auth.md) · [05 — Email Ingestion & Bill Parsing](05-email-ingestion-and-bill-parsing.md) · [06 — Financial Ledger & Splitting Engine](06-financial-ledger-and-splitting-engine.md) · [07 — Australian Banking & Reconciliation](07-australian-banking-and-reconciliation.md) · [08 — Data Model & API Contracts](08-data-model-and-api-contracts.md)

---

## 1. User Personas, RBAC Mapping & Zero-HA-Friction Adoption Paths (F03)

Share-house software fails the moment a single non-technical housemate refuses to install an app or loses trust in the head tenant's tooling. Every authentication boundary, role permission, and delivery channel in the **ShareHouse Home Assistant App (Add-on)** is therefore engineered around five concrete share-house personas mapped to four canonical RBAC roles (`admin`, `member`, `guest`, `former_tenant`) plus an external zero-login Landlord/Property Manager workflow.

### 1.1 Detailed 5-Persona Analysis

#### Persona 1: Head Tenant / Leaseholder (`admin`)
- **Profile & Technical Literacy**: Operates Home Assistant OS (HA Green, Raspberry Pi 4/5, or Mini PC), holds the primary lease and/or utility accounts (e.g., Origin Energy, AGL, Aussie Broadband, Sydney Water / Yarra Valley Water), and often fronts payments via a dedicated house bank account or personal account.
- **Core Motivations**: Eliminate 2–4 hours/month of manual PDF transcription, spreadsheet proration, and awkward payment-reminder messages; demonstrate complete billing transparency by attaching original utility PDFs automatically; preserve an auditable paper trail for bond and tenancy disputes.
- **Primary Frictions & Risks**:
  - Bears 100% of initial setup effort — if onboarding exceeds ~5–10 minutes or demands manual YAML / Grocy-style master data, adoption stalls.
  - Faces social friction if perceived as a controlling "tech administrator" (the ACM CSCW 2024 power-asymmetry failure mode).
  - Faces personal financial exposure if connecting a mixed personal/house bank account instead of a dedicated house account (such as an Up Everyday / Up Essentials Saver account).
- **ShareHouse Response**: Guided 5-minute zero-YAML Onboarding Wizard (auto-importing existing HA users via Core WS `config/auth/list`), automated email ingestion into a side-by-side HITL Review Queue with 1-click `[Approve & Split]`, permissive local PDF parsing (`pdfplumber` + `pikepdf` + `pypdfium2` — explicitly excluding AGPL-3.0 `PyMuPDF`), and fail-closed `PRIVATE_QUARANTINE` bank triage.

#### Persona 2: Regular Housemate (`member`)
- **Profile & Technical Literacy**: Smartphone-native adult (iOS/Android) willing to use the Home Assistant Companion App for basic home controls; expects consumer-grade polish comparable to Splitwise or Tricount.
- **Core Motivations**: Immediate clarity on *"What do I owe right now?"*, *"Why is electricity A$70.46 this quarter?"*, and *"Whose turn is it for bins tonight?"* with zero password friction.
- **Primary Frictions & Risks**:
  - Locked out immediately if the App ships with `panel_admin: true` (enforced server-side on Ingress since Supervisor 2026.10.2, per [`hassio-addons/app-mealie#56`](https://github.com/hassio-addons/app-mealie/issues/56)).
  - Rejects Grocy-style master-data overhead and ChoreOps-style parent/child approval gates.
  - Rejects opaque presence tracking via HA `person.*` or room motion sensors.
- **ShareHouse Response**: Passwordless HA sidebar Ingress (`panel_admin: false`, resolved strictly via `X-Remote-User-Id`), mobile-first responsive UI with HA 2026.8 iframe safe-area support, 1-tap Companion App Actionable Notifications (`[Mark Paid]`, `[Done]`, `[Swap]`), 1-tap PayID/BPAY copy actions, and resident-controlled privacy toggles backed by a Sensor-Binding Transparency Ledger.

#### Persona 3: Casual / Low-Tech Housemate (`member` — Zero-HA-Friction Critical Persona)
- **Profile & Technical Literacy**: **The adoption make-or-break persona.** Has zero interest in Home Assistant, refuses to install the HA Companion App or create an HA login, and interacts with household admin purely through email, bank apps, group chat, and physical kitchen cues.
- **Core Motivations**: Know exactly what to transfer, verify the original utility bill is legitimate, and see chore turns without adopting "another smart-home app."
- **Primary Frictions & Risks**: If even one of four housemates opts out, the head tenant is forced back into manual spreadsheets and WhatsApp bill screenshots.
- **ShareHouse Response**: First-class resident record (`ha_user_id = NULL`, role `member`) served across **three zero-HA-install touchpoints**: automated per-bill & weekly email digests with AU PayID/BSB/BPAY + Osko memo tags, a privacy-locked Kitchen Wall-Tablet Kiosk Mode, and an optional `:8098` External Web Portal using passkey or magic-link login with zero access to HA smart-home controls.

#### Persona 4: Landlord / Property Manager (External — Zero Login / Outbound Only)
- **Profile & Technical Literacy**: Real estate agency property manager (PropertyMe / Console Cloud / email) or private landlord communicating strictly via email; operationally and legally **must never receive Home Assistant credentials or Ingress access**.
- **Core Motivations**: Structured maintenance reports (timestamped photos, severity, location) and clear rent records without fragmented SMS chains.
- **ShareHouse Response**: **Zero account, zero inbound portal access, zero attack surface.** Outbound formatted emails and 1-click self-contained PDF packets (Maintenance Escalation Packet with chronological photo timeline and prior communication log; Rent Receipt Summary Packet).

#### Persona 5: Incoming / Outgoing Housemate (`member` ↔ `former_tenant`, plus `guest` for Short-Term Stays)
- **Profile & Technical Literacy**: Transitional resident moving in mid-cycle, staying short-term as a guest/subletter, or moving out while quarterly utility bills and bond refunds are still pending.
- **Core Motivations**:
  - *Incoming*: Fast orientation (Wi-Fi QR, bin schedule, rules, room split transparency, PayID details).
  - *Short-Term Guest / Subletter*: View Wi-Fi, house rules, public calendar events, and any explicitly assigned chores/expenses without seeing historical household finances.
  - *Outgoing*: Fair day-prorated final utility/rent/bond settlement PDF so everyone parts amicably — paired with clean revocation of HA logins and smart-lock PINs ([ZimaSpace Household Accounts Guide](https://shop.zimaspace.com/blogs/support-tips/home-assistant-shared-account-or-separate-household-accounts)).
- **ShareHouse Response**: Auto-generated Onboarding Pack, time-bounded `guest` role (`expires_at` auto-revocation), one-click Move-Out Final Settlement Generator, 6-step Offboarding Revocation Checklist (HA user removal + `lock_code_manager` / Matter Lock Manager PIN revocation), and read-only `former_tenant` role that auto-deactivates once `net_balance_cents == 0`.

---

### 1.2 Persona-to-RBAC & Dual-Listener Access Matrix

| Persona | Canonical RBAC Role | Primary Access Path | Authentication & Identity Resolution | Permitted Capabilities | Explicitly Prohibited Capabilities |
|---|---|---|---|---|---|
| **1. Head Tenant / Leaseholder** | `admin` | HA Sidebar Ingress (`:8099`, `panel_admin: false`) | Supervisor (`172.30.32.2`) injects `X-Remote-User-Id` → verified against Core WS `config/auth/list` (`is_owner`/`is_admin`) or App promotion. Fails closed `401`/`403` if absent. | App settings, email & bank adapters, HITL bill approval/override, resident lifecycle & room weights, `PRIVATE_QUARANTINE` bank triage, maintenance escalation, read-only audit log. | Cannot mutate or delete `audit_events`; cannot silently enable `person.*` or sub-meter opt-in for another resident; cannot bypass `PRIVATE_QUARANTINE` without explicit promotion. |
| **2. Regular Housemate (HA User)** | `member` | HA Sidebar / Companion App Ingress (`:8099`, `panel_admin: false`) | Supervisor (`172.30.32.2`) injects `X-Remote-User-Id` → mapped to Resident (auto-linked or invite-claimed). Never keyed on `X-Remote-User-Name` (omitted on OIDC). | View shared bills & original PDFs, dispute/comment on bills, log ad-hoc expenses + receipts, mark own share paid, complete/skip/swap chores, edit shared supplies, submit maintenance tickets, vote in polls, view audit log & Sensor Transparency Ledger, toggle OWN opt-in privacy settings. | Cannot view admin's `PRIVATE_QUARANTINE` bank transactions or `/data/vault.db` secrets; cannot alter others' privacy opt-ins; cannot silently edit approved bills. |
| **3. Casual / Low-Tech Housemate (No HA Account)** | `member` (`ha_user_id = NULL`) | (a) Email Digests; (b) Kitchen Kiosk; (c) Opt-in `:8098` Portal (`ports: {"8098/tcp": null}`) | Email: outbound only. Kiosk: scoped LAN token (shared ops only). `:8098`: Single-use invite → Passkey (WebAuthn) / Email+Password / 15-min Magic Link + `HttpOnly; Secure; SameSite=Lax` cookie. NEVER trusts `X-Remote-User-*`. | Full `member` web UX via `:8098` portal; read-only itemized bill math & payment instructions via email; 1-tap chores & supplies on Kiosk. Zero access to HA Core devices. | Zero access to HA smart-home controls, Ingress `:8099`, admin vault, or private bank feeds. |
| **4. Landlord / Property Manager** | *None (External)* | Outbound Email & PDF Packets only | None (zero account, zero portal credentials). | Receives maintenance escalation packets (dated photo timeline + log) and rent-receipt summaries exported by `admin`. | Zero inbound access to ShareHouse, HA Core, Ingress `:8099`, or Portal `:8098`. |
| **5a. Incoming / Short-Term Guest or Subletter** | `guest` (`expires_at` enforced) | Ingress `:8099` (restricted HA user) OR `:8098` expiring invite | `X-Remote-User-Id` OR time-bounded `:8098` invite; auto-revoked at `expires_at`. | Read-only House Info Hub (Wi-Fi QR, bin nights, rules), public calendar events, and explicitly assigned chores or guest-specific expenses. | Zero access to household financial ledger, historical bills, rent/bond figures, maintenance history, polls, or audit log. |
| **5b. Outgoing / Former Housemate** | `former_tenant` (`move_out_date` set) | `:8098` External Portal (if enabled) OR Emailed Settlement PDF | Read-only settlement account; auto-deactivates once `net_balance_cents == 0` and settlement confirmed. | Read-only view of own historical splits, source PDFs for occupied periods, and Move-Out Final Settlement Statement (prorated rent, utility accrual, bond reconciliation). | Zero access to post-move-out bills, active chores, noticeboard, polls, calendar, HA Ingress (HA user revoked), or smart-home controls. |

> **Dual-Listener Isolation Invariant ([HA Ingress Guide](https://contributors.home-assistant.io/apps/guides/ingress/), [HA Security Guide](https://contributors.home-assistant.io/apps/guides/security/))**:
> - **Listener A (`:8099`, Ingress)**: Accepts connections **exclusively** from Supervisor IP `172.30.32.2` (`allow 172.30.32.2; deny all;`), enforces `panel_admin: false`, and fails closed (`401`/`403`) whenever `X-Remote-User-Id` is absent.
> - **Listener B (`:8098`, Optional External Portal)**: Configured in `specs/config.yaml` as `ports: {"8098/tcp": null}` (disabled by default; zero Supervisor security rating penalty). Enforces independent app session auth (passkey / invite / magic-link), CSRF protection, rate limiting, and optional `POST http://supervisor/auth` (`auth_api: true` using the `X-Supervisor-Token` header — **never** `Authorization: Bearer`, which returns `401`). Listener B unconditionally strips and **never trusts** `X-Remote-User-*` headers.

---

### 1.3 Zero-HA-Friction Adoption Architecture (4 Channels)

1. **Channel 1 — Automated Per-Bill & Weekly Email Digests (Outbound SMTP)**:
   - Fired automatically on `sharehouse_bill_approved` and on a configurable weekly digest schedule (e.g., Sunday 18:00).
   - **Exact Digest Anatomy**:
     - *Subject*: `[ShareHouse · 42 Maple St] Electricity Bill Approved — Your Share: A$70.46 (Due 28 Apr)`
     - *Summary Card*: Current net house balance, due date, and bill category.
     - *Transparent Math Block*: `New Charges: A$253.68` (explicitly excluding `A$180.00` unpaid `Previous Balance` arrears), day-by-day occupancy proration (`90 / 90 days` active; Days 1–60 split across 4 active residents at `A$42.28` each + Days 61–90 split across 3 active residents after Jordan's move-out under `absorb_by_active`), equal room weights, and Hamilton cent-debt rounding disclosure (`Sam/Priya A$70.47 (+1¢*)`, `Alex A$70.46`, `Jordan A$42.28`).
     - *Australian Payment Block*: **PayID** (`house42@example.com`, verified payee name), **BSB / Account** (`633-123 / 123456789`, e.g., Up Essentials Saver), **Recommended Osko Memo Tag** (`SH-2026-04-ELEC`, leveraging ISO 20022's 280-character NPP reference field for automatic bank reconciliation per [AusPayPlus Osko](https://www.auspayplus.com.au/solutions/osko)), and **BPAY Biller Code + CRN** if paid directly to the utility ([AusPayPlus BPAY](https://www.auspayplus.com.au/solutions/bpay)).
     - *7-Day Operational Digest & Calendar Block*: Weekly digests optionally append the next 7 days of scheduled chores, bin nights, calendar events, and needed supplies (plus a link to the resident's tokenized `.ics` calendar feed) so low-tech housemates stay aligned without opening an app.
     - *Source Proof*: Original utility PDF attached (configurable) or authenticated link to `:8098`, plus clear dispute reply instructions.
2. **Channel 2 — Kitchen Wall-Tablet Kiosk Mode**:
   - Fullscreen browser / Fully Kiosk Browser / HA WallPanel display mounted in a common area showing operational state only (Today's Chores, Tonight's Bin Night, Shared Supplies, Noticeboard, Upcoming 7-Day Calendar, and an *Aggregated* Bill Due Countdown).
   - **Privacy & Financial Guardrail Default**: Individual balances, personal arrears, and bank transactions are **hidden by default** so guests and housemates never encounter public financial shaming. Kiosk `BearerAuth` tokens (`:8098`) **cannot** directly post financial ledger splits (`equal_split`/`house_kitty` with `amount_cents > 0` via `/consumables/{item_id}/bought` queue as `PENDING_CONFIRMATION` in `pending_action_queue` for resident confirmation) or execute peer chore swaps (`/swap`) or away-skips (`/skip`), which require authenticated resident identity.
3. **Channel 3 — Optional `:8098` External Web Portal**:
   - Disabled by default (`ports: {"8098/tcp": null}`). When opted in behind a reverse proxy, Tailscale, or Cloudflare Tunnel, the head tenant issues a single-use **Resident Invite Link / QR Code**. The casual housemate enrolls a Passkey or uses a 15-minute Magic Link in Safari/Chrome and gains full `member` household UX with zero exposure to Home Assistant lights, locks, cameras, or automations.
4. **Channel 4 — Outbound Landlord / Property Manager Packets**:
   - One-click dated HTML email + self-contained PDF exports from the Maintenance Tracker or Lease/Rent views — zero login links, zero Home Assistant exposure.

```mermaid
flowchart LR
    subgraph HA["Home Assistant Core & Supervisor (HAOS)"]
        UI["HA Sidebar / Companion App"] -->|"HTTPS + ingress_session"| SUP["Supervisor Proxy (172.30.32.2)"]
        NOTIF["Companion Push (iOS/Android)"]
    end

    subgraph SH["ShareHouse App Container (slug: sharehouse)"]
        ING["Ingress Listener :8099 (172.30.32.2 ONLY, X-Remote-User-Id, panel_admin: false)"]
        EXT["Optional Portal :8098 (ports: null default, Passkey/Magic-Link, ignores X-Remote-User)"]
        APP_CORE["FastAPI Core + RBAC Engine (admin · member · guest · former_tenant)"]
        SMTP["Outbound Digest & PDF Engine"]
    end

    SUP -->|"X-Ingress-Path + X-Remote-User-Id"| ING
    NOTIF <-->|"Core REST/WS API"| APP_CORE
    ING --> APP_CORE
    EXT --> APP_CORE
    APP_CORE --> SMTP

    P1["Head Tenant (admin)"] --> UI
    P2["Regular Housemate (member)"] --> UI
    P3["Low-Tech Housemate (member)"] -->|"Optional Reverse Proxy / LAN"| EXT
    EMAIL["Per-Bill & Weekly Digests (PayID / Osko Tag / PDF)"] -->|"Zero-Install Email"| P3
    KIOSK["Kitchen Wall Tablet (Kiosk)"] -->|"Restricted Kiosk Token"| EXT
    SMTP -->|"PDF Packets Only"| P4["Landlord / PM (No Login)"]
    P5["Former Tenant (former_tenant)"] -->|"Read-Only Until A$0.00"| EXT
    SMTP --> EMAIL
```

---

## 2. Anti-Surveillance & Interpersonal Trust Guardrails (F04)

### 2.1 Empirical, Academic & Legal Grounding

The primary failure mode of smart-home share-house software is **perceived surveillance and administrative power asymmetry**, not missing features. ShareHouse's trust model is grounded in five verified sources:

1. **Empirical Conflict Baseline (Nationwide UK 2,000+ Survey)**: **83%** of share-house residents experience disagreements — driven by **cleaning (60%)**, **food/supplies (33%)**, **bills (30%)**, **belongings (29%)**, **noise (18%)**, **money (18%)**, and **overnight guests (17%)** ([Nationwide News](https://www.nationwide.co.uk/media/news/house-share-from-hell-brits-reveal-lack-of-sharing-leads-to-housemate-squabbles); corroborated by [Shelter England](https://england.shelter.org.uk/housing_advice/private_renting/shared_housing_problems) and [UCSC Housemate Conflict Guide](https://communityrentals.ucsc.edu/living/housemate-conflict/)).
2. **ACM CSCW 2024 — Shared Home Smart-Device Power Asymmetry**: *"Security and Privacy Perspectives of People Living in Shared Home Environments"* ([arXiv:2409.09363v2](https://arxiv.org/html/2409.09363v2); [ACM CSCW Blog](https://medium.com/acm-cscw/could-my-roommate-spy-on-me-ce389dbb915d)) documents acute power asymmetry between the **"tech administrator"** who runs smart-home hubs and non-admin housemates who fear passive monitoring and opaque data collection.
3. **Aalborg University 2025 — Unpacking Smart-Home "Creepiness"**: *"Unpacking creepiness: a study on smart home sensor surveillance"* ([VBN AAU](https://vbn.aau.dk/en/publications/unpacking-creepiness-a-study-on-smart-home-sensor-surveillance/)) concludes that preventing creepiness requires **(1) hybrid privacy controls (manual + automated)**, **(2) real-time transparency into active sensors**, and **(3) accessible resident-level privacy toggles** controllable by every housemate individually.
4. **Multi-User Home Assistant Hygiene**: Shared HA credentials undermine per-user accountability and leave departed roommates with persistent access; individual HA accounts and structured offboarding are mandatory ([ZimaSpace Guide](https://shop.zimaspace.com/blogs/support-tips/home-assistant-shared-account-or-separate-household-accounts)).
5. **Australian Privacy & Banking Law**: Although **Privacy Act 1988 (Cth) Section 16** exempts purely personal/household affairs ([OAIC Privacy Act](https://www.oaic.gov.au/privacy/privacy-legislation/the-privacy-act)), exposing a head tenant's personal salary or retail spending from a mixed bank account destroys household trust — mandating fail-closed `PRIVATE_QUARANTINE`. Simultaneously, **ASIC ePayments Code Clause 12.2** ([ASIC June 2022 PDF](https://download.asic.gov.au/media/lloeicwb/epayments-code-published-02-june-2022.pdf)) strips bank fraud indemnification if banking passwords are disclosed to third parties — mandating our hard architectural prohibition on screen scraping.

### 2.2 Operationalizing the 6 Concrete Trust Guardrails

| # | Guardrail | Architectural & Data-Model Enforcement | Resident-Facing UX Surface | Explicitly Prohibited Anti-Patterns |
|---|---|---|---|---|
| **G1** | **Opt-In & Symmetric Visibility** | `resident_privacy_settings` stores per-resident opt-in flags (`presence_away_opt_in = FALSE`, `submeter_attribution_opt_in = FALSE`), **strictly OFF by default**. Only the owning resident (matching `X-Remote-User-Id` or `:8098` `user_id`) can toggle their own flag; `admin` cannot silently enable tracking for another `member`. | **Sensor-Binding Transparency Ledger** (`House → Privacy & Sensors`, readable by every `admin` and `member`): lists every HA entity ShareHouse queries (`person.*`, `sensor.*_energy`, `todo.*`, `calendar.*`), exact retention rules, and a 1-tap `[Revoke My Opt-In]` toggle. | Silent admin binding of `person.*` entities; hidden sensor queries invisible to non-admin housemates. |
| **G2** | **Coarse-Grained Presence Only** | When a resident opts in to `person.*` Away-Mode, ShareHouse computes and persists **ONLY** `presence_status ∈ {HOME, AWAY}` and `away_since_date` (ISO date `YYYY-MM-DD`, populated only after absence exceeds `>= 3` consecutive days). Raw `state_changed` timestamps and GPS attributes are discarded in memory and **never written to SQLite**. | Shows `"Away (since 12 Apr)"` on chore rotation and optional proration previews. | **Hard Ban**: Never store, log, chart, or display GPS coordinates (`latitude`/`longitude`), exact arrival/departure clock times (`"Sam arrived at 02:14 AM"`), geofence zones, bedroom motion/door logs, or automated overnight-guest detection via Wi-Fi/motion. |
| **G3** | **Human-Confirmed Billing (HITL)** | Every email-parsed bill and occupancy-prorated split lands in `NEEDS_REVIEW` (`sharehouse_bill_needs_review`). Auto-posting is OFF by default; even if later enabled for a trusted fixed vendor, anomalies (>1.5×/2×), carried-over arrears (`previous_balance_cents > 0`), and mid-cycle proration **always** force HITL review. | Side-by-side **HITL Bill Review & Split Preview Screen** displaying original PDF, `new_charges_cents` vs `previous_balance_cents` separation, day-overlap math, Hamilton cent split, and a shared dispute/comment thread. | Silently debiting residents from unverified email scrapes; splitting `total_amount_due_cents` when unpaid `previous_balance_cents > 0` exists; hiding source PDFs. |
| **G4** | **Non-Punitive Peer Tone** | Zero automated late fees, zero automated chore fines, zero public-shaming red leaderboards. Explicitly rejects **ChoreOps** (`ad-ha/kidschores-ha` v1.0 March 2026) parent-approval/penalty workflows and **Nipto** competitive points/gems races ([ChoreOps](https://github.com/ad-ha/kidschores-ha), [Nipto](https://nipto.app/)). | Calm, adult peer copy across UI, push notifications, and email digests; optional **Quarterly Fairness Balance View** using neutral horizontal distribution bars (no ranks, trophies, or shame badges); private 1-to-1 gentle nudges. | `"OVERDUE! Alex failed chores (-10 pts)"`; automatic "$5 bin fine"; requiring `admin` sign-off before an adult peer's chore counts as done; listing individual rent arrears on the Kitchen Wall Tablet. |
| **G5** | **Immutable Append-Only Audit Trail** | Every financial, split, approval, edit, dispute, payment confirmation, privacy toggle, and resident lifecycle mutation appends a row to `audit_events` bound to `actor_user_id`, `action_type`, `entity_ref`, `before_json`, `after_json`, and UTC `created_at`. SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers raise `ABORT`. | **Activity & Audit Log** screen (read-only for all active `admin` and `member` residents) plus inline per-bill history drawer. | Silent edits or deletes of posted bills; admin-only hidden audit trails; mutable ledger rows (amendments MUST post reversing + replacement double-entry journals). |
| **G6** | **Fail-Closed Financial Privacy (`PRIVATE_QUARANTINE`)** | Every transaction ingested from a **mixed personal/house bank account** (via Up Bank API, CDR bridge, CSV/OFX, DKIM email alert, or mobile push) defaults strictly to `visibility_scope = PRIVATE_QUARANTINE` (readable ONLY by the owning `admin`). Only explicit housemate inflow matches, BPAY/utility bill matches, or manual admin promotion move a row to `SHARED_HOUSE`. | Non-admin residents NEVER see raw personal checking balances or personal retail transactions; they see ONLY the **Virtual House Pool Balance** (derived purely from `SHARED_HOUSE` ledger entries) and promoted house items. Onboarding actively recommends a free dedicated house account (**Up Everyday** / **Up Essentials Saver** [Aug 2026] / **2Up PayID** [Dec 2025], [Up Tree](https://up.com.au/tree/)). | Default-shared personal bank feeds; exposing a head tenant's real checking balance to housemates; screen-scraping bank passwords (banned under ASIC ePayments Code Clause 12.2). |

### 2.3 Peer Copywriting & UX Tone Standard

| Scenario | Prohibited (Punitive / Surveillance Tone) | Standard ShareHouse Peer Copy |
|---|---|---|
| Chore due tonight | `"Alex has NOT done the bins yet! Overdue in 2h."` | `"Bin night tonight — Alex's turn. [Mark Done] [Request Swap]"` |
| Chore overdue 24h | `"PENALTY: Kitchen clean is 1 day late! (-5 pts)"` | `"Gentle nudge: Kitchen clean was due yesterday — still good to knock it out today, or tap Request Swap?"` |
| Away-mode prompt | `"Sensors detected you left the house for 4 days."` | `"Looks like you've been away since 12 Apr — pause your chore turns until you're back? [Pause Turns] [Keep Active]"` |
| Bill arrears guard | `"WARNING: House is in DEBT! Pay A$420 immediately."` | `"Heads-up: Origin bill includes A$180.00 carried over from last cycle. Only A$240.00 in new charges will be split."` |
| Wall-tablet bills card | `"Sam owes A$420 (LATE!) · Jordan owes A$65"` | `"Next house bill due in 14 days (Electricity · A$253.68 total) — check your phone or email digest for your share."` |

---

## 3. Household Operations: Peer Chores, Shared Consumables & Tenancy Governance (F05)

### 3.1 Peer Chore Rotation System

Engineered directly against the #1 share-house conflict driver (**60% cleaning**):

1. **Fair Assignment Algorithms**:
   - **Strict Round-Robin**: Deterministic ring of eligible active residents (`role ∈ {admin, member}`, `away_mode == false`, not excluded from the chore) — ideal for fixed-cadence duties like weekly Bin Night.
   - **Effort-Normalized Least-Done Fairness**: Assigns the next turn to the eligible resident with the lowest rolling effort-weighted completion score normalized by active non-away days over the trailing 90 days. Prevents new move-ins or residents returning from a holiday from receiving back-to-back catch-up chores.
   - **Claimable Ad-Hoc Pool**: Irregular chores (mowing, oven deep-clean, fridge wipe) sit in a shared pool where any resident can claim and log completion for fairness credit.
2. **Effort Weights & Quarterly Fairness Balance View (v1.1)**:
   - Chores carry a house-agreed **Effort Weight (`1`–`5` points)** (*Bins out* = `1`, *Wipe benches / dishwasher* = `2`, *Vacuum common areas* = `3`, *Bathroom deep-clean* = `4`, *Yard / oven clean* = `5`).
   - The **Quarterly Fairness Balance View** displays calm horizontal distribution bars adjusted for active days present (`Alex: 26% · Sam: 25% · Priya: 25% · Jordan: 24%`) with zero rankings, zero red penalties, and zero monetary fines.
3. **1-Tap Skip, Snooze & Fair Swap State Machine**:
   - Tapping **`[Request Swap]`** (Ingress UI, `:8098` External Portal, or Actionable Push — disallowed on unauthenticated Kitchen Kiosk) proposes a targeted trade or open broadcast (*"Anyone free to swap bins tonight?"*). Accepting atomically exchanges the current turn **and** compensates the following rotation slot so the helper never pulls two turns in a row.

```mermaid
stateDiagram-v2
    [*] --> SCHEDULED : Rotation engine generates occurrence
    SCHEDULED --> SKIPPED_AWAY : Confirmed Away-Mode reassigns to next peer
    SCHEDULED --> DUE : Scheduled due date reached (emit sharehouse_chore_due)
    DUE --> COMPLETED : Tap Done or NFC tag_scanned (emit sharehouse_chore_completed)
    DUE --> SNOOZED : Tap Snooze (+4h or +1d)
    SNOOZED --> DUE : Snooze timer expires
    DUE --> SWAP_REQUESTED : Tap Request Swap (targeted or open broadcast)
    SWAP_REQUESTED --> SWAPPED : Peer accepts swap (swaps current and next slot)
    SWAPPED --> DUE : New assignee notified
    SWAP_REQUESTED --> DUE : Swap declined or expired
    DUE --> OVERDUE_GENTLE : Grace window elapsed (single neutral nudge)
    OVERDUE_GENTLE --> COMPLETED : Tap Done or NFC tag_scanned (emit sharehouse_chore_completed)
    OVERDUE_GENTLE --> SWAP_REQUESTED : Tap Request Swap
    COMPLETED --> [*]
    SKIPPED_AWAY --> [*]
```

4. **Manual & Opt-In `person.*` Away-Mode**:
   - **Manual Away-Mode (v1.0 Default)**: Residents set planned away dates (`away_from`, `away_until`) in two taps; rotation skips them cleanly without accruing debt turns.
   - **Opt-In `person.*` Presence-Assisted Away-Mode (v1.1)**: Active **only** if the resident explicitly toggles `presence_away_opt_in = TRUE` on their own privacy settings. When HA reports `person.* == not_home` for `>= N` consecutive full days (default `3`), ShareHouse sends a private confirmation prompt to that resident only — away-mode activates strictly upon human tap.
5. **Deep-Clean & Routine Inspection Checklists (v1.1)**:
   - Milestone checklists linked to House Calendar events (e.g., *"Routine Rental Inspection — Thu 15 May 10:00"*) with claimable weighted sub-tasks so inspection prep is visibly shared.
6. **NFC Tag Triggers (`tag_scanned`)**:
   - Subscribes to HA Core WebSocket `tag_scanned` ([HA Tags](https://www.home-assistant.io/integrations/tag/)). Scanning a sticker on the wheelie bin lid or broom closet resolves `event.context.user_id` → mapped Resident → marks the due chore `COMPLETED`, emits `sharehouse_chore_completed`, and sends a confirmation toast.
7. **HA Events & 3-Button Actionable Push**:
   - Emits `sharehouse_chore_due` and `sharehouse_chore_completed` on the HA event bus and sends Companion push actions strictly within Android's 3-button ceiling: `SH_CHORE_<ID>_COMPLETE`, `SH_CHORE_<ID>_SWAP`, `SH_CHORE_<ID>_SKIP`.

### 3.2 Shared Consumables (Zero-Friction Anti-Grocy Design)

Grocy's heavyweight "Manage Master Data" schema and the May 2025 removal of its unmaintained HACS integration ([Phil Hawthorne](https://philhawthorne.com/automating-your-shopping-list-with-home-assistant-and-grocy/), [SSD Nodes](https://www.ssdnodes.com/learn/homebox-vs-grocy-vs-inventree)) demonstrate that roommates abandon ERP-style inventory tools within weeks. ShareHouse delivers a 1-tap shared supplies workflow synced natively with Home Assistant:

1. **Bidirectional HA `todo.*` / Shopping List Sync**:
   - **Phase 1 (v1.0)**: Syncs with an existing HA `todo.*` list (e.g., `todo.shopping_list` or `todo.house_supplies`, [HA Shopping List](https://www.home-assistant.io/integrations/shopping_list/)) via Core REST `POST /core/api/services/todo/add_item`, `todo/update_item`, `todo/remove_item`, and `POST /core/api/services/todo/get_items?return_response`, unlocking immediate **HA Assist voice entry** (*"Hey Assist, add dish soap to house supplies"*).
   - **Phase 2 (HACS Companion Integration)**: Exposes a native `todo.sharehouse_supplies` entity directly in HA Core.
2. **Two Configurable Cost Modes**:
   - **Mode A — `"Bought It"` → Auto-Split (v1.0 Default)**: Tapping `[Bought It]` opens a 3-second modal (`Cost (optional): A$18.50` · `[Upload Receipt]` · `Equal Split / House Kitty`). Submitting records integer minor units (`1850` cents), posts an immutable double-entry ledger transaction with Hamilton rounding, clears the item from `todo.*`, and writes an `AuditEvent`.
   - **Mode B — `"Who Bought Last"` Turn-Taking Rotation (v1.1)**: For inexpensive `$3–$5` staples (dish soap, sponges, bin liners, oil, salt), avoids ledger micro-clutter by tracking a simple buyer turn (*"Dish soap · Last bought by Priya (14 Mar) → **Jordan's turn next**"*).
3. **Idempotent NFC Pantry Restock**: Scanning an NFC sticker inside the pantry or under the sink adds the mapped staple to Supplies & HA `todo.*` idempotently (no duplicate items if tapped twice).

### 3.3 Tenancy & Household Governance

1. **Resident Directory, Room Weights & Occupancy Proration**:
   - Stores `display_name`, `role` (`admin`|`member`|`guest`|`former_tenant`), `ha_user_id` (nullable for low-tech residents), `email`, `payid_or_alias` (for NPP/Osko matching), `room_id`, `room_weight` (e.g., Master Ensuite `1.30`, Standard `1.00`, Study `0.85`), `move_in_date`, `move_out_date`, `bond_amount_cents` (int64), `bond_lodgement_ref` (e.g., NSW RBO / VIC RTBA / QLD RTA), and `emergency_contact` (restricted to `admin` + self).
   - `[move_in_date, move_out_date]` directly drives day-overlap occupancy proration in [06 — Financial Ledger & Splitting Engine](06-financial-ledger-and-splitting-engine.md) under the house's explicit vacancy policy (`absorb_by_active` | `charge_house_fund` | `charge_landlord`).
2. **Guided Onboarding Pack (Incoming Housemate)**:
   - One-click shareable view & printable PDF: locally rendered **Wi-Fi QR Code**, **Bin Night Schedule**, **House Rules Summary** (with acknowledgement button), **Room & Split Transparency Card** (room weight, PayID/BSB, Osko memo tag), and choice between **HA Ingress (`:8099`)** or **Zero-HA-Friction** (Email Digests + Kitchen Kiosk + optional `:8098` invite).
3. **Guided Offboarding Checklist (Outgoing Housemate)**:
   - 6-step completion gate triggered when `move_out_date` is set: (1) generate & audit Move-Out Final Settlement PDF; (2) confirm final net transfer cleared (`net_balance_cents == 0`); (3) **revoke Home Assistant User Account** (deep-link to HA People/Users settings); (4) **revoke Smart-Lock PIN** (`raman325/lock_code_manager` / Matter Lock Manager, [GitHub](https://github.com/raman325/lock_code_manager), [Matter Lock Manager](https://smarthomeassistant.co.uk/articles/smart-security/home-assistant-matter-lock-manager)); (5) remove `person.*` / sub-meter bindings and email forwarding rules; (6) transition resident to `former_tenant` (read-only until settled).
4. **Maintenance & Repair Issue Tracker (v1.1)**:
   - Captures `title`, `category` (`plumbing`|`electrical`|`appliance`|`structural`|`pest`|`internet`|`other`), `location`, `severity` (`urgent`|`high`|`normal`|`low`), chronological **Photo & Note Timeline** stored in `/data/attachments/` (protected by `backup: cold` in v1.0 and `VACUUM INTO` hot backups in v1.1), and workflow states (`REPORTED` → `TRIAGED` → `LANDLORD_NOTIFIED` → `TRADIE_SCHEDULED` → `RESOLVED` → `CLOSED`).
   - **Landlord Escalation Packet**: 1-click dated HTML email + PDF export with embedded photos and follow-up timestamps — zero landlord login required.
5. **House Info Hub, Asset & Condition Vault & Living House Rules**:
   - Versioned Markdown rules (quiet hours, overnight guests, cleaning standards, thermostat baselines, pets) with non-punitive resident acknowledgements and historical version view, plus a local **Lease, Asset & Condition Vault** (`household_assets`, `asset_service_logs`, `condition_reports`): tracks shared vs personal borrowable vs `"Do Not Use"` property boundaries, appliance manuals/warranties/service intervals, utility shutoff valve/switchboard photos, buyout rules at move-out, and entry/exit condition photo evidence.
6. **Noticeboard, Polls & Opt-In Shared Meal Plans**:
   - **Noticeboard**: Pinned household notices automatically mirrored to the Kitchen Wall-Tablet Kiosk.
   - **Polls & Voting**: Supports both **`named`** ballots (e.g., *"Upgrade NBN to 100/20?"*) and **`anonymous_ballot`** (e.g., *"Approve prospective housemate Taylor?"* — separates voter participation records from ballot choices so every resident votes once without peer pressure, enforced by SQLite `poll_votes` ballot-type triggers). Enforces configurable **quorum** (default `>= 75%` of active `admin` + `member`, or `100%` unanimous for lease/housemate approvals), explicit deadline, and explicit tie-breaking rule (`status_quo_wins` or `reopen_discussion` — never a silent admin override).
   - **Opt-In Meal Plans (`meal_plans`)**: Households can optionally coordinate shared dinners (`meal_date`, cook, participating housemates, recipe URL, ingredient list) with a 1-tap **"Add Ingredients to Supplies"** action syncing directly to `consumables` and HA `todo.*`.
7. **Shared House Calendar, Color-Coding & Tokenized `.ics` Feed (HA `local_calendar` / CalDAV Sync)**:
   - Tracks overnight guests, gatherings, exam/quiet-hour blocks, routine inspections, bin nights, and bill due dates with per-resident `calendar_color_hex` coding, recurrence rules (`recurrence_rrule`), and participant tags.
   - **Tokenized `.ics` Subscription Feed (`GET /api/v1/calendar/feed.ics`)**: Residents can mint revocable SHA-256-hashed **read-only outbound** `.ics` feed URLs (`calendar_subscriptions`) for Apple Calendar, Google Calendar, or Outlook (including calendar events, chore turns, due-date titles, and optional meals — zero private financial balances or bank details).
   - **Verified Bidirectional HA `local_calendar` / CalDAV Sync & Inbound Poll Contract**: Because Home Assistant Core does **not** expose `calendar.delete_event` or `calendar.update_event` as REST services (and `calendar.get_events` omits event `uid`), **Phase 1** creates events via Core REST `POST /core/api/services/calendar/create_event`, polls inbound changes + `uid`s via `GET /core/api/calendars/<entity_id>?start=...&end=...` (reconciling events created/edited directly inside HA's native Calendar UI by `ha_calendar_event_uid` into `house_calendar_events` without duplicate echo loops), and deletes modified/cancelled events via **Core WebSocket `calendar/event/delete`**. External `.ics` URLs (`feed.ics`) remain strictly outbound read-only subscriptions, while **Phase 2 (HACS Companion Integration)** exposes native `calendar.sharehouse_bills`, `calendar.sharehouse_chores`, and `calendar.sharehouse_events` entities directly in HA Core.
8. **Low-Friction Chore & Consumables Micro-Interactions**:
   - **Peer `"Thanks!"` Acknowledgements (`chore_acknowledgements`)**: Positive one-tap appreciation reactions on completed chores (never punitive deductions).
   - **After-Completion & HA-State Chores**: Supports fixed `rrule`, `after_completion_days` (e.g., *"Mop floor 14 days after last done"*), and `ha_state_trigger` (e.g., *"Empty dishwasher when `binary_sensor.dishwasher_done` turns on"*).
   - **`"Shopping Trip Ping"` & Optional Stock/Barcode Tracking**: One-tap `"Heading to Woolworths (20 min) — need anything?"` push prompt, optional `stock_qty <= min_stock_qty` decrement restock, and EAN/UPC barcode scan lookup.

---

## 4. UI/UX Information Architecture, Wireframes & HA Frontend Mechanics (F06)

### 4.1 Responsive Information Architecture & Role Visibility Matrix

- **Mobile Viewport (`< 768px`, Primary HA Companion App Ingress target)**: Fixed 5-tab bottom navigation bar respecting HA 2026.8 bottom safe-area insets: **Home** (`/`), **Bills** (`/bills`), **Chores** (`/chores`), **Supplies** (`/supplies`), and **House** (`/house`).
- **Desktop / Tablet Viewport (`>= 768px`)**: Collapsible left icon rail (auto-collapsed at `768–1199px` inside HA Ingress to avoid double-sidebar clutter alongside HA's sidebar; expanded at `>= 1200px` or standalone `:8098`).
- **Kitchen Wall-Tablet Kiosk Mode (`/kiosk`, `>= 1024px` Landscape)**: Full-bleed chrome-free grid with `>= 48×48px` touch targets, live SSE/WebSocket updates, and a visible Privacy Lock indicator.

| Screen / Route | `admin` | `member` | `guest` | `former_tenant` | `Kiosk` |
|---|---|---|---|---|---|
| **Home Dashboard (`/`)** | Full + HITL badge | Full personal summary | Limited Welcome Card | Final Settlement Card only | Redirects to `/kiosk` |
| **Bills & Split Ledger (`/bills`)** | Full + Edit/Approve + Cashflow Runway | Read shared + Dispute + Mark Paid + Comment | Hidden (`403`) | Own occupied periods only | Hidden (Aggregate due countdown only) |
| **HITL Review Queue (`/bills/review`)** | Full Approve/Edit/Reject | Read-only preview (if shared) | Hidden (`403`) | Hidden (`403`) | Hidden |
| **Bank Feed & `PRIVATE_QUARANTINE` (`/banking`)** | Full (own private + promote + rules + forecast) | Hidden (sees promoted house pool & aggregate forecast only) | Hidden (`403`) | Hidden (`403`) | Hidden |
| **Move-Out Settlement (`/settlements/:id`)** | All residents + PDF Export | Own preview | Hidden (`403`) | Own final settlement + PDF | Hidden |
| **Chores & Rotation (`/chores`)** | Full + Configure | Full (Done/Swap/Away/Thank) | Assigned chores only | Hidden (`403`) | Today's Chores (Done only; Swap/Away require resident auth) |
| **Shared Supplies (`/supplies`)** | Full | Full | Read-only / Add | Hidden (`403`) | Add / Turn-rotation (Financial splits queue to `PENDING_CONFIRMATION`) |
| **House Calendar & Meals (`/house/calendar`)** | Full + `.ics` + Meals | Full + `.ics` + Meals | Public events only | Hidden (`403`) | Next 7 days preview |
| **Noticeboard & Polls (`/house/polls`)** | Full | Full (Vote/Post) | Notices only (no vote) | Hidden (`403`) | Notices only (no private polls) |
| **Maintenance Tracker (`/house/maintenance`)** | Full + Landlord PDF Export | Report + Photo Timeline | Hidden (`403`) | Hidden (`403`) | Open urgent badge only |
| **House Info, Assets & Rules (`/house/info`)** | Full + Edit + Condition Vault | Read + Acknowledge + Assets | Read (Wi-Fi, bins, rules) | Hidden (`403`) | Wi-Fi QR & Bin Night widget |
| **Privacy & Sensor Ledger (`/house/privacy`)** | Full + Own toggles | Full visibility + Own toggles | Hidden (`403`) | Hidden (`403`) | Hidden |
| **Immutable Audit Log (`/house/audit`)** | Read-only (all events) | Read-only (shared events) | Hidden (`403`) | Own settlement events | Hidden |
| **System Settings & Vault (`/settings`)** | Full + Archive Export/Import | Hidden (`403`) | Hidden (`403`) | Hidden (`403`) | Hidden |

---

### 4.2 High-Detail Screen Wireframes (5 Core Flows)

#### Wireframe 1: Mobile Ingress Home Dashboard (`390×844` + HA 2026.8 Safe Area)
```text
+--------------------------------------------------+
| [=== HA 2026.8 Top Safe-Area Inset (env/msg) ===]|
+--------------------------------------------------+
| ShareHouse · 42 Maple St       [🔔 2]  [Alex 👤] |
+--------------------------------------------------+
| ┌──────────────────────────────────────────────┐ |
| │ YOUR NET BALANCE                 AUD · Live  │ |
| │   You owe Sam:  A$70.46                      │ |
| │   Next due: 28 Apr · Electricity (Origin)    │ |
| │   [ 📋 Copy PayID & Tag ]   [ ✓ Mark Paid ]  │ |
| └──────────────────────────────────────────────┘ |
|                                                  |
| [SHOWN TO ADMIN ONLY]                            |
| ┌──────────────────────────────────────────────┐ |
| │ 📥 1 Bill Waiting for Review                 │ |
| │ Origin Energy · A$253.68 (96% · Arrears!)    │ |
| │ [ Review & Split → ]                         │ |
| └──────────────────────────────────────────────┘ |
|                                                  |
| TODAY'S CHORES & BINS                 See all →  |
| ┌──────────────────────────────────────────────┐ |
| │ 🗑️ Put Recycling & Red Bins Out (Tonight)    │ |
| │    Assigned: You · Alex (1 pt)               │ |
| │    [ ✓ Done ]   [ ⇄ Swap ]   [ ⏰ Snooze ]   │ |
| ├──────────────────────────────────────────────┤ |
| │ 🧽 Wipe Kitchen Benches (Due Thu)            │ |
| │    Assigned: Priya (2 pts) · Active          │ |
| └──────────────────────────────────────────────┘ |
|                                                  |
| UPCOMING BILLS                        See all →  |
| ┌──────────────────────────────────────────────┐ |
| │ ⚡ Origin Electricity · Due 28 Apr           │ |
| │    Your share A$70.46 / A$253.68   [PDF 📄]  │ |
| │ 🌐 Aussie Broadband  · Due 01 May (AutoPay)  │ |
| │    Your share A$24.75 / A$99.00    [Paid ✓]  │ |
| └──────────────────────────────────────────────┘ |
|                                                  |
| QUICK ACTIONS                                    |
| [ + Log Expense ]  [ + Add Supply ]  [ 🌴 Away ] |
+--------------------------------------------------+
|  🏠 Home  | 🧾 Bills | ✓ Chores | 🛒 List | 🏘 House |
| [== HA 2026.8 Bottom Safe-Area Inset (env/msg) =]|
+--------------------------------------------------+
```

#### Wireframe 2: HITL Bill Review & Split Preview (Arrears Guard + Hamilton Rounding)
```text
+-----------------------------------------------------------------------------------+
| ← Bills / Review Queue   Origin Energy · Electricity (Q1 2026)     [PDF Split ▤]  |
+-----------------------------------------+-----------------------------------------+
| SOURCE DOCUMENT PREVIEW (Original PDF)  | EXTRACTED BILL & SPLIT PREVIEW          |
| [Page 1/3] [- 100% +] [Download PDF]    | Tier: YAML Template · Confidence: 0.96  |
| ┌─────────────────────────────────────┐ | Validation: [PASS ✓]  GST: 10% (A$23.06)|
| │  ORIGIN ENERGY PTY LTD              │ |                                         |
| │  Account: 4001234567                │ | ⚠ ARREARS GUARD ACTIVE (Anti-Double-Pay)|
| │  NMI: 41023456789 (Actual Read ✓)   │ | ┌─────────────────────────────────────┐ |
| │  Period: 01 Jan 2026 – 31 Mar 2026  │ | │ Previous Balance:      A$180.00     │ |
| │  ---------------------------------  │ | │ Payments Received:      A$0.00      │ |
| │  Previous Balance:        $180.00   │ | │ New Charges (Q1):      A$253.68  ◀──│ |
| │  Payments Received:         $0.00   │ | │ Adjustments/Credits:    A$0.00      │ |
| │  New Charges (incl GST):  $253.68   │ | │ Total Amount Due:      A$433.68     │ |
| │  TOTAL AMOUNT DUE:        $433.68   │ | │ ----------------------------------- │ |
| │  Due Date: 28 Apr 2026              │ | │ SPLITTING PRINCIPAL:   A$253.68     │ |
| │                                     │ | │ (A$180.00 unpaid arrears excluded)  │ |
| │  [BPAY] Biller Code: 12345          │ | └─────────────────────────────────────┘ |
| │         CRN: 9876543210 (Fixed)     │ |                                         |
| │  Usage: 842.0 kWh                   │ | BILL METADATA               [Edit ✎]    |
| └─────────────────────────────────────┘ | Period: 2026-01-01 → 2026-03-31 (90 d)  |
|                                         | Due: 2026-04-28 · Method: BPAY Manual   |
| AUDIT & DISPUTE THREAD (Visible to All) | Split Rule: [Day-Overlap Prorated ▾]    |
| • 02 Apr 08:14 · Auto-ingested via IMAP | Vacancy Policy: absorb_by_active        |
|   SHA-256 verified · SPF/DKIM PASS      | (Days 1–60: 4 active; Days 61–90: 3)    |
| • [ 💬 Add note or flag discrepancy ]   | HAMILTON SPLIT PREVIEW (Sum = A$253.68) |
|                                         | Resident   Days  Weight   Share  Tie    |
|                                         | Sam        90/90  1.00   A$70.47 (+1¢*) |
|                                         | Priya      90/90  1.00   A$70.47 (+1¢*) |
|                                         | Alex       90/90  1.00   A$70.46        |
|                                         | Jordan     60/90  1.00   A$42.28 (Moved)|
|                                         | *2/3 rem tie: Sam & Priya lowest debt   |
|                                         |                                         |
|                                         | [ Flag / Dispute ] [ Save Draft ]       |
|                                         | [ ✓ Approve, Post Ledger & Notify All ] |
+-----------------------------------------+-----------------------------------------+
```

#### Wireframe 3: Move-Out Final Settlement & Offboarding Revocation Checklist
```text
+-----------------------------------------------------------------------------------+
| ← Residents / Jordan Lee      MOVE-OUT FINAL SETTLEMENT         [📄 Export PDF]   |
+-----------------------------------------------------------------------------------+
| RESIDENT: Jordan Lee (Room 3 · Weight 1.00)     STATUS: Outgoing (→ former_tenant)|
| Occupancy: 2025-03-01 → 2026-03-01 (Move-Out)   Vacancy Policy: absorb_by_active  |
+-----------------------------------------------------------------------------------+
| 1. ITEMIZED SETTLEMENT LEDGER (64-Bit Integer Minor Units · AUD)                  |
| ┌───────────────────────────────────────────────────────────────┬───────────────┐ |
| │ Line Item & Transparent Calculation                           │   Amount      │ |
| ├───────────────────────────────────────────────────────────────┼───────────────┤ |
| │ Opening Ledger Balance (Feb NBN & shared supplies)            │    -A$34.75   │ |
| │ Prorated Rent (Final Cycle: 22 Feb – 28 Feb · 7/14 days)      │   -A$145.00   │ |
| │ Accrued Unbilled Electricity (Est: 60d × A$0.768/d hist avg)  │    -A$46.08   │ |
| │   ↳ Basis: [Historical Daily Avg ▾] (or Opt-In HA Meter kWh)  │               │ |
| │ Accrued Unbilled Water (Est: 60d × A$0.220/d, GST-free 0%)    │    -A$13.20   │ |
| │ Shared House Kitty Share Refund (1/4 of A$120.00 pool)        │    +A$30.00   │ |
| │ Bond / Security Deposit Held (Ref: NSW RBO #B-8841201)        │ +A$1,160.00   │ |
| ├───────────────────────────────────────────────────────────────┼───────────────┤ |
| │ NET FINAL TRANSFER (House → Jordan Lee)                       │   +A$950.97   │ |
| └───────────────────────────────────────────────────────────────┴───────────────┘ |
| Payment Destination: Jordan Lee · PayID jordan@example.com · Memo: SH-SETTLE-2026 |
| [ ✓ Mark Settlement Transfer Paid ]   [ ✉ Email Statement PDF to Jordan ]         |
+-----------------------------------------------------------------------------------+
| 2. OFFBOARDING & SMART-HOME SECURITY REVOCATION CHECKLIST (6 STEPS)               |
|   [✓] 1. Final settlement PDF generated & attached to immutable Audit Log         |
|   [ ] 2. Confirm net transfer cleared (net_balance_cents == 0)                    |
|   [ ] 3. Revoke Jordan's Home Assistant User Account  [ Open HA Users Settings ↗ ]|
|   [ ] 4. Revoke Smart-Lock PIN (Lock Code Manager / Matter Lock)  [ Check Lock ↗ ]|
|   [ ] 5. Remove Jordan's person.jordan binding & email forwarding rules           |
|   [ ] 6. Transition Jordan to former_tenant (read-only until A$0.00)              |
+-----------------------------------------------------------------------------------+
```

#### Wireframe 4: Kitchen Wall-Tablet Kiosk Mode (`1280×800` Landscape · Privacy-Locked Default)
```text
+-----------------------------------------------------------------------------------+
| 🏡 42 MAPLE ST · SHAREHOUSE     Tue 14 Apr · 18:40     [🔒 Financial Privacy: ON] |
+-----------------------------------------+-----------------------------------------+
| 🗑️ TONIGHT'S BIN NIGHT                   | 🧾 HOUSE BILLS SUMMARY (Aggregate Only) |
| ┌─────────────────────────────────────┐ | ┌─────────────────────────────────────┐ |
| │ 🟡 YELLOW RECYCLING + 🔴 RED WASTE  │ | │ Next Bill Due in 14 Days            │ |
| │ Put out by 20:00 · Alex's Turn      │ | │ ⚡ Electricity · A$253.68 total     │ |
| │       [ ✓ MARK BINS OUT ]           │ | │ (Individual balances hidden on wall │ |
| └─────────────────────────────────────┘ | │  — check your phone or email digest)│ |
|                                         | └─────────────────────────────────────┘ |
| ✓ TODAY'S & UPCOMING CHORES             | 🛒 SHARED SUPPLIES (Synced: todo.*)     |
| ┌─────────────────────────────────────┐ | ┌─────────────────────────────────────┐ |
| │ • Bins Out — Alex (Due Today)       │ | │ [ ] Toilet Paper (24-pk)  [Bought ✓]│ |
| │   [ ✓ Done ]                        │ | │ [ ] Dish Soap (Jordan's turn next)  │ |
| │ • Wipe Kitchen — Priya (Due Thu)    │ | │     [Bought ✓]                      │ |
| │   [ ✓ Done ]                        │ | │ [ ] Bin Liners (50L)      [Bought ✓]│ |
| │ • Bathroom Clean — Sam (Due Sun)    │ | │                                     │ |
| │   [ ✓ Done ]                        │ | │ [ + Tap to Add Item ]               │ |
| └─────────────────────────────────────┘ | └─────────────────────────────────────┘ |
+-----------------------------------------+-----------------------------------------+
| 📌 HOUSE NOTICEBOARD & NEXT 7 DAYS CALENDAR                                       |
| • [Notice] Water mains maintenance Thu 16 Apr 09:00–11:00 (fill kettle beforehand)|
| • [Calendar] Fri 17 Apr: Priya's sister staying overnight (Guest Room)            |
| • [Poll Open] Upgrade NBN to 100/20? (3/4 voted · closes Sun) [Scan QR to Vote]   |
+-----------------------------------------------------------------------------------+
```

#### Wireframe 5: 5-Minute Zero-YAML Onboarding Wizard
```mermaid
flowchart LR
    S1["Step 1: House & Region (Name, AUD, Vacancy Policy, Bin Nights)"] --> S2["Step 2: Residents & Rooms (Auto-import HA users, Room Weights, Low-Tech Email)"]
    S2 --> S3["Step 3: Bills & AU Bank (Dedicated IMAP / M365 Device Code, Up Bank PAT / CDR / CSV)"]
    S3 --> S4["Step 4: Chores & Supplies (Starter Templates, HA todo.* & optional v1.1 calendar.* Sync)"]
    S4 --> S5["Step 5: Privacy & Invites (Transparency Ledger, Wi-Fi QR, Digests / :8098 Invites)"]
```

```text
+-----------------------------------------------------------------------------------+
| ShareHouse Setup Wizard   [1. House] → [2. People] → (3. Bills/Bank) → 4 → 5      |
+-----------------------------------------------------------------------------------+
| STEP 3 OF 5 — AUTOMATED BILLS & AUSTRALIAN BANKING (100% Optional · Skippable)    |
|                                                                                   |
| A. AUTOMATED BILL EMAIL INGESTION                                                 |
|   (•) Dedicated House Mailbox — IMAP/TLS + App Password [⭐ Recommended · Private]|
|       e.g., 42maple.bills@gmail.com or Fastmail alias                             |
|       IMAP Host: [ imap.gmail.com ] Port: [ 993 ]  App Password: [ •••••••••••• ] |
|   ( ) Outlook.com / Microsoft 365 — Device Code Flow (No redirect URL needed)     |
|   ( ) Manual PDF/EML Upload Only (Configure later)                                |
|                                                                                   |
| B. AUSTRALIAN BANK RECONCILIATION (Optional)                                      |
|   (•) Up Bank Native API (A$0 · Real-Time · Read-Only PAT)                        |
|       Tip: Use an Up Essentials Saver or 2Up account for zero personal-spend leak.|
|       PAT: [ up:yeah:•••••••••••••••• ]  Account: [ 42 Maple Bills (Essentials) ▾]|
|   ( ) Regulated AU CDR Bridge (BankSync A$10/mo · Redbark A$19/mo · PocketSmith)  |
|   ( ) Free OFX / CSV / PDF Statement Importer + Westpac/NAB DKIM Alert Emails     |
|   ( ) Skip Bank Sync (Manual "Mark Paid" only)                                    |
|                                                                                   |
| 🛡 TRUST & COMPLIANCE NOTICE                                                       |
|   • ShareHouse NEVER asks for your online banking password (screen scraping is    |
|     banned under ASIC ePayments Code Clause 12.2 to protect your fraud cover).    |
|   • Mixed personal accounts default to PRIVATE_QUARANTINE (fail-closed).          |
|                                                                                   |
| [ ← Back ]                              [ Skip for Now ]   [ Test & Continue → ]  |
+-----------------------------------------------------------------------------------+
```

---

### 4.3 HA Ingress Frontend Mechanics & HA 2026.8 Iframe Safe-Area Support

1. **Static SPA Served by FastAPI (0 MB Node Runtime RAM)**: Built with **React 19 + TypeScript + Vite (`base: './'`) + Tailwind CSS + shadcn/ui** into `/app/static/` and served directly by FastAPI.
2. **Sanitized `X-Ingress-Path` Injection (CVE-2025-11360 Defense)**: On every request for `index.html`, FastAPI validates `X-Ingress-Path` strictly with `re.fullmatch(r"\A/api/hassio_ingress/[A-Za-z0-9_-]{8,128}\Z", path)` (or empty string on `:8098`), HTML-attribute-escapes it into `<meta name="ingress-path" content="...">`, and configures React Router `basename` plus API fetch prefixing (`${ingressPath}/api/v1/...`).
3. **Dynamic PWA Manifest, Service Worker & Offline IndexedDB Outbox ([`home-assistant/supervisor#6605`](https://github.com/home-assistant/supervisor/issues/6605))**: FastAPI serves `/manifest.webmanifest` dynamically using `X-Ingress-Path` for `start_url` and `scope`, emits `Service-Worker-Allowed: /`, and sends authenticated requests with `credentials: "include"`. Offline-safe PWA caching stores read views plus an **IndexedDB mutation outbox** keyed by client-generated UUID `idempotency_key` (allowing supermarket `"Add Supply"` / `"Bought It"`, chore completion, and ad-hoc expense drafts offline, replaying idempotently once back on LAN/VPN).
4. **HA 2026.8 Iframe Safe-Area Handshake ([HA Core 2026.8 Dev Blog](https://developers.home-assistant.io/blog/2026/07/31/frontend-component-updates-2026.8/))**: Subscribes to parent safe-area inset updates (enforcing `event.source === window.parent` before reading `event.data`) so edge-to-edge backgrounds extend behind notches while headers and mobile bottom tabs pad cleanly, with automatic `env(safe-area-inset-*)` fallback when running standalone on `:8098`:

```typescript
// src/lib/haSafeArea.ts
export function initHaSafeAreaSubscription(): () => void {
  const root = document.documentElement;
  root.style.setProperty("--sh-safe-top", "env(safe-area-inset-top, 0px)");
  root.style.setProperty("--sh-safe-right", "env(safe-area-inset-right, 0px)");
  root.style.setProperty("--sh-safe-bottom", "env(safe-area-inset-bottom, 0px)");
  root.style.setProperty("--sh-safe-left", "env(safe-area-inset-left, 0px)");

  if (window.parent === window) return () => {};

  const onMessage = (event: MessageEvent) => {
    if (event.source !== window.parent) return;
    const data = event.data;
    if (!data || typeof data !== "object") return;
    const insets = data.safeAreaInsets ?? data.properties?.safeAreaInsets;
    if (insets && typeof insets === "object") {
      if (typeof insets.top === "number") root.style.setProperty("--sh-safe-top", `${insets.top}px`);
      if (typeof insets.right === "number") root.style.setProperty("--sh-safe-right", `${insets.right}px`);
      if (typeof insets.bottom === "number") root.style.setProperty("--sh-safe-bottom", `${insets.bottom}px`);
      if (typeof insets.left === "number") root.style.setProperty("--sh-safe-left", `${insets.left}px`);
    }
  };

  window.addEventListener("message", onMessage);
  window.parent.postMessage(
    { type: "home-assistant/subscribe-properties", handleSafeArea: true },
    "*"
  );

  return () => window.removeEventListener("message", onMessage);
}
```

```css
.sh-header { padding-top: var(--sh-safe-top, env(safe-area-inset-top, 0px)); }
.sh-bottom-nav { padding-bottom: var(--sh-safe-bottom, env(safe-area-inset-bottom, 0px)); }
```

---

### 4.4 Companion App Actionable Notification UX & Custom HA Event Catalog

All interactive push notifications obey two hard platform invariants ([HA Companion Actionable Notifications](https://companion.home-assistant.io/docs/notifications/actionable-notifications/)):
- **Canonical Action ID Grammar**: `SH_<DOMAIN>_<ENTITY_ID>_<ACTION>` (globally unique across the HA event bus and idempotent per `(action_id, entity_version)`).
- **Android 3-Button Cap**: Maximum **3 action buttons** per notification across both Android and iOS for uniform cross-platform UX.

#### Complete 10-Event Catalog & Push Mapping

| Custom HA Event | Audience | Notification / Automation Role | Push Actions (Strictly ≤ 3) | Deep-Link `uri` |
|---|---|---|---|---|
| `sharehouse_bill_received` | `admin` / Automations | Fired when raw utility email/PDF passes dedup & enters extraction pipeline | *(Event-bus automation trigger; no spam push until review ready)* | `/sharehouse/bills` |
| `sharehouse_bill_needs_review` | `admin` | `"Bill ready for review: Origin Energy (A$253.68)"` | `SH_BILL_42_APPROVE`, `URI` (`"Open Review"`), `SH_BILL_42_DISMISS` | `/sharehouse/bills/review/42` |
| `sharehouse_bill_approved` | Assigned `member` / `admin` | `"Origin Electricity split — your share: A$70.46 (due 28 Apr)"` | `SH_BILL_42_MARK_PAID`, `URI` (`"View PDF"`), `SH_BILL_42_DISPUTE` (`textInput`) | `/sharehouse/bills/42` |
| `sharehouse_bill_due` | Unpaid `member` / `admin` | `"Friendly reminder: Origin Electricity share (A$70.46) due in 2 days"` | `SH_BILL_42_MARK_PAID`, `URI` (`"View PDF"`), `SH_BILL_42_DISPUTE` (`textInput`) | `/sharehouse/bills/42` |
| `sharehouse_arrears_detected` | `admin` | `"Arrears guard: Origin bill includes A$180.00 carried over"` | `URI` (`"Review Arrears"`) | `/sharehouse/bills/review/42` |
| `sharehouse_payment_matched` | `admin` (or payer) | `"Matched A$70.46 PayID from Alex → Origin Electricity"` | `SH_PAYMENT_88_CONFIRM`, `URI` (`"Open Match"`), `SH_PAYMENT_88_REJECT` | `/sharehouse/banking/matches/88` |
| `sharehouse_payment_confirmed` | Payer / Automations | `"Payment confirmed: A$70.46 credited to Origin Electricity"` | *(Informational confirmation replacing tag)* | `/sharehouse/bills/42` |
| `sharehouse_chore_due` | Assigned resident | `"Bin night tonight — your turn!"` | `SH_CHORE_17_COMPLETE`, `SH_CHORE_17_SWAP`, `SH_CHORE_17_SKIP` | `/sharehouse/chores` |
| `sharehouse_chore_completed` | Automations / Kiosk | Clears active chore notification tag & updates MQTT/Kiosk state | *(Event-bus trigger for ambient automations)* | `/sharehouse/chores` |
| `sharehouse_cdr_consent_expiring` | `admin` | `"BankSync CDR consent expires in 7 days (CDR Rule 4.14)"` | `URI` (`"Open Renewal"`), `SH_CDR_3_RENEW`, `SH_CDR_3_SNOOZE` | `/sharehouse/settings/banking` |

#### Concrete Core REST Push Payload (`POST /core/api/services/notify/mobile_app_<id>`)
```json
{
  "title": "Bin night tonight — Alex's turn",
  "message": "Yellow Recycling & Red Waste out by 20:00.",
  "data": {
    "tag": "SH_CHORE_17",
    "group": "sharehouse_chores",
    "url": "/sharehouse/chores",
    "clickAction": "/sharehouse/chores",
    "actions": [
      { "action": "SH_CHORE_17_COMPLETE", "title": "Mark Done" },
      { "action": "SH_CHORE_17_SWAP", "title": "Request Swap" },
      { "action": "SH_CHORE_17_SKIP", "title": "Snooze Tomorrow" }
    ]
  }
}
```

#### Identity Enforcement & iOS Background Drop Fallback (`home-assistant/iOS#6266`)
1. **Strict `event.context.user_id` Verification**: Upon receiving `mobile_app_notification_action` over `ws://supervisor/core/websocket`, ShareHouse maps `event.context.user_id` → Resident, rejects (`warn` + `AuditEvent`) unknown, revoked (`former_tenant`), or unauthorized roles (e.g., a `member` attempting `SH_BILL_42_APPROVE`), enforces `(action_id, entity_version)` idempotency, and replaces the active notification `tag` with a confirmation state.
2. **iOS Background Network-Drop Resilience (`home-assistant/iOS#6266`)**: Because iOS can silently drop background notification action callbacks on cellular transitions (`NSURLErrorDomain -999`, zero client retry), **every actionable push corresponds to a persistent row in the resident's In-App Pending Actions Queue** (top of Screen 1) and on the Kitchen Wall Tablet for chores. For financial actions (`SH_BILL_42_APPROVE`, `SH_BILL_42_MARK_PAID`), ShareHouse sends an immediate tag-replacement receipt (`"✓ Recorded: Marked A$70.46 paid"`) so residents never guess whether a background tap succeeded.

---

## 5. Verified References & Source URL Index

1. **Nationwide UK Share-House Conflict Survey (2,000+ residents)**: `https://www.nationwide.co.uk/media/news/house-share-from-hell-brits-reveal-lack-of-sharing-leads-to-housemate-squabbles`
2. **Shelter England — Shared Housing Problems**: `https://england.shelter.org.uk/housing_advice/private_renting/shared_housing_problems`
3. **UCSC — Housemate Conflict Guide**: `https://communityrentals.ucsc.edu/living/housemate-conflict/`
4. **ACM CSCW 2024 — Shared Home Privacy Study**: `https://arxiv.org/html/2409.09363v2` and `https://medium.com/acm-cscw/could-my-roommate-spy-on-me-ce389dbb915d`
5. **Aalborg University 2025 — Smart Home Sensor Surveillance**: `https://vbn.aau.dk/en/publications/unpacking-creepiness-a-study-on-smart-home-sensor-surveillance/`
6. **ZimaSpace — Multi-User Home Assistant Accounts Guide**: `https://shop.zimaspace.com/blogs/support-tips/home-assistant-shared-account-or-separate-household-accounts`
7. **ChoreOps (KidsChores v1.0 March 2026)**: `https://github.com/ad-ha/kidschores-ha` and `https://community.home-assistant.io/t/choreops-level-up-your-household-tasks/995326`
8. **Nipto**: `https://nipto.app/`
9. **Grocy / HA Shopping List Friction**: `https://philhawthorne.com/automating-your-shopping-list-with-home-assistant-and-grocy/` and `https://www.ssdnodes.com/learn/homebox-vs-grocy-vs-inventree`
10. **Lock Code Manager & Matter Lock Manager**: `https://github.com/raman325/lock_code_manager` and `https://smarthomeassistant.co.uk/articles/smart-security/home-assistant-matter-lock-manager`
11. **HA Ingress & Security Guides**: `https://contributors.home-assistant.io/apps/guides/ingress/` and `https://contributors.home-assistant.io/apps/guides/security/`
12. **HA Supervisor `panel_admin` Enforcement (2026.10.2)**: `https://github.com/hassio-addons/app-mealie/issues/56`
13. **HA Supervisor PWA / Ingress (`#6605`)**: `https://github.com/home-assistant/supervisor/issues/6605`
14. **HA Core 2026.8 Frontend Safe-Area Handling**: `https://developers.home-assistant.io/blog/2026/07/31/frontend-component-updates-2026.8/`
15. **HA Companion Actionable Notifications & iOS Background Drop (`home-assistant/iOS#6266`)**: `https://companion.home-assistant.io/docs/notifications/actionable-notifications/` (issue ref: `home-assistant/iOS#6266`)
16. **HA Tags & Shopping List Integrations**: `https://www.home-assistant.io/integrations/tag/` and `https://www.home-assistant.io/integrations/shopping_list/`
17. **Australian Privacy Act 1988 (Cth) Section 16 (OAIC)**: `https://www.oaic.gov.au/privacy/privacy-legislation/the-privacy-act`
18. **ASIC ePayments Code (June 2022, Clause 12.2)**: `https://download.asic.gov.au/media/lloeicwb/epayments-code-published-02-june-2022.pdf`
19. **Up Bank Product Tree (Up Essentials Saver / 2Up PayID)**: `https://up.com.au/tree/`
20. **AusPayPlus — Osko & BPAY**: `https://www.auspayplus.com.au/solutions/osko` and `https://www.auspayplus.com.au/solutions/bpay`
21. **CDR Rule 4.14 (12-Month Consent Expiry)**: `https://redbark.com/docs/compliance/consent-and-data`
