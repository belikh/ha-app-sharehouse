# 07 — Australian Banking APIs, CDR Open Banking & Payment Reconciliation

> **Document Owner**: Milestone M4 (`docs/07-australian-banking-and-reconciliation.md`)  
> **Features Covered**: **F19** (AU Bank & Aggregator Landscape), **F20** (CDR Regulatory & Personal Bridges), **F21** (Native Up Bank API v1 & Dedicated Account Setup), **F22** (Hard Screen-Scraping Ban & Tier 3 Zero-Cost Non-API Ingestion), **F23** (Pluggable `TransactionSource` Bus, `BankTransactionEvent` Schema, Deduplication, NPP/BPAY Reconciliation & Privacy Quarantine)  
> **Canonical Machine-Readable Schema**: [`specs/bank-transaction-event.schema.json`](../specs/bank-transaction-event.schema.json) (JSON Schema Draft 2020-12)  
> **Related Architecture Documents**: [Executive Overview](../README.md) · [Product Vision](./01-research-and-product-vision.md) · [Personas & Governance](./02-user-personas-ux-and-governance.md) · [HA App Platform](./03-ha-addon-platform-architecture.md) · [Security, Privacy & Auth](./04-security-privacy-and-auth.md) · [Email & Bill Parsing](./05-email-ingestion-and-bill-parsing.md) · [Financial Ledger & Splitting](./06-financial-ledger-and-splitting-engine.md) · [Data Model & API Contracts](./08-data-model-and-api-contracts.md) · [Implementation Roadmap](./09-implementation-roadmap-and-testing-plan.md) · [`bill-extraction.schema.json`](../specs/bill-extraction.schema.json) · [`config.yaml`](../specs/config.yaml) · [`schema.sql`](../specs/schema.sql) · [`openapi.yaml`](../specs/openapi.yaml)

---

## Executive Summary & Architectural Philosophy

Closing the share-house financial loop requires reconciling **two independent streams**: incoming utility invoices ([`docs/05-email-ingestion-and-bill-parsing.md`](./05-email-ingestion-and-bill-parsing.md)) and real-world bank cashflows (housemate rent/bill transfers in, utility BPAY/Direct Debit/PayTo settlements out). In Australia as of December 2026, retail bank transaction ingestion is shaped by three hard realities:

1. **Up Bank Monopoly on Free Direct Consumer APIs**: Exactly **one** mainstream Australian retail bank — **Up Bank** (a brand of Bendigo and Adelaide Bank Limited, ABN 11 068 049 178) — offers a free, official, consumer-accessible Personal Access Token (PAT) API with real-time HMAC-signed webhooks. Every Big Four bank (CommBank, Westpac, NAB, ANZ/ANZ Plus) and every other retail Authorised Deposit-taking Institution (ADI) gates programmatic retail transaction access exclusively behind Australia's **Consumer Data Right (CDR)** / Open Banking regime.
2. **2026 CDR Representative Breakthrough**: Direct ACCC CDR accreditation costs **A\$50,000–A\$100,000+/year**, making it impossible for self-hosted open-source apps. However, under the ACCC's updated *Third-party data sharing use cases guidance* (27 January 2026, **Scenario 1(b)**), commercial CDR Representatives (**BankSync** at A\$10/mo and **Redbark** at A\$19/mo) lawfully bridge 100+ Australian banks to personal self-hosted Home Assistant instances via regulated, password-free OAuth/OTP consent, REST APIs, and signed webhooks.
3. **Zero-Tolerance Legal & Interpersonal Privacy Guardrails**: ShareHouse enforces a **hard architectural prohibition on screen-scraping and credential-sharing** (to prevent users forfeiting fraud indemnification under **ASIC ePayments Code Clause 12.2**) and a **fail-closed Mixed-Account Privacy Quarantine** (defaulting every transaction on mixed accounts to `PRIVATE_QUARANTINE`) so a head tenant's personal spending can never leak to housemates.

### Three-Tier Pluggable Ingestion Philosophy

ShareHouse decouples every upstream bank source behind a uniform Python 3.12+ [`TransactionSource`](#51-pluggable-transactionsource-architecture--capability-matrix) interface publishing canonical [`BankTransactionEvent`](../specs/bank-transaction-event.schema.json) messages:

| Ingestion Tier | Target Australian Users | Cost | Latency | Trust Level | Phase |
|---|---|---|---|---|---|
| **Tier 1 — Native Direct API** (`up_api`) | Dedicated **Up Bank** account (**Up Everyday**, **Up Essentials Saver**, or **2Up**) | **A\$0 / Free** | **Real-time (<5s)** webhooks + automatic LAN polling fallback | `authoritative_api` | **Phase 1 (v1.0)** |
| **Tier 2 — Regulated CDR Bridges** (`banksync`, `redbark`, `pocketsmith`, `simplefin`) | Any of 100+ AU banks (CBA, Westpac, NAB, ANZ, Macquarie, ING, mutuals) wanting hands-free automation | **A\$10–A\$19/mo** | Scheduled delta webhooks or REST polling | `authoritative_api` | **Phase 2 (v1.1)** |
| **Tier 3 — Universal Zero-Cost Non-API** (`ofx_import`, `csv_import`, `pdf_import`, `email_alert`, `android_notification`, `ios_shortcut`) | **100% of AU banks** at zero ongoing cost | **A\$0 / Free** | Batch file import (`authoritative_file`) + near-real-time DKIM email / mobile push (`verified_dkim_email` / `tentative_push`) | Upgraded automatically within ±3 days | **Phase 1 (v1.0)** |

```mermaid
flowchart LR
    subgraph T1["Tier 1: Native Free API (Phase 1)"]
        UP["Up Bank API v1\n(PAT + HMAC Webhooks / LAN Poll)"]
    end

    subgraph T2["Tier 2: Regulated AU CDR Bridges (Phase 2)"]
        BS["BankSync\n(Fiskil CDR Rep · A$10/mo)"]
        RB["Redbark\n(Fiskil CDR Rep · Pass-Through · SimpleFIN)"]
        PS["PocketSmith API v2\n(Basiq / Mastercard CDR)"]
    end

    subgraph T3["Tier 3: Universal $0 Non-API (Phase 1)"]
        FILE["OFX / QFX / CSV / PDF Importer\n(/share/sharehouse/bank_imports/)"]
        MAIL["DKIM-Verified Bank Alert Emails\n(Westpac / NAB / St.George)"]
        PUSH["Mobile Push Forwarding\n(Android HA Companion / iOS 27 Shortcuts)"]
    end

    UP --> BUS["Unified BankTransactionEvent Bus\n(specs/bank-transaction-event.schema.json)"]
    BS --> BUS
    RB --> BUS
    PS --> BUS
    FILE --> BUS
    MAIL --> BUS
    PUSH --> BUS

    BUS --> DEDUP["Deduplication & Cross-Source\n+/-3d Trust Upgrade Engine"]
    DEDUP --> QUAR{"Fail-Closed\nPrivacy Quarantine\n(PRIVATE_QUARANTINE)"}

    QUAR -->|"Unmatched / Personal /\nUnverified Spoof"| ADMIN["Admin-Only Quarantine UI\n(HA Ingress :8099 RBAC)"]
    QUAR -->|"Matched Inflow (NPP/Osko/PayID)\nor Matched Outflow (BPAY/DD/PayTo)"| MATCH["AU Payment Rail\nReconciliation Engine\n(Memo + Subset-Sum + BPAY)"]

    MATCH -->|"Exact / Unique Overpay"| LEDGER["Immutable Double-Entry Ledger\n(/data/sharehouse.db)"]
    MATCH -->|"Ambiguous / Delta"| HITL["Admin HITL Review Queue"]
    LEDGER --> HAEVT["HA Custom Events\n(sharehouse_payment_matched /\nsharehouse_payment_confirmed)"]
```

---

## 1. Exhaustive Australian Bank, Fintech & Aggregator Landscape (F19)

### 1.1 Australian Retail Banking API Reality (December 2026)

Unlike the United Kingdom or New Zealand (where Akahu offers free Personal Apps), Australia does **not** have a free individual Open Banking API credential tier for consumers. All Australian Authorised Deposit-taking Institutions (ADIs) have been mandatory CDR Data Holders since **1 July 2021**, and **Up Bank** remains the sole mainstream retail bank offering a free personal API token. Furthermore, retail statement export capabilities have fragmented significantly — most notably **CommBank's new NetBank**, which dropped OFX and QIF export support entirely, leaving CSV and PDF as its only offline formats.

### 1.2 Matrix 19A — Australian Retail Banks, Mid-Tiers, Mutuals & Fintechs

| # | Institution (Legal Entity / ABN) | Retail Consumer Personal API? | CDR Data Holder? | Retail Statement Export Formats & History | Instant Alert Emails / Push | Self-Hosted HA Feasibility | ShareHouse Recommendation & Verified Caveats |
|---|---|---|---|---|---|---|---|
| 1 | **Up Bank** *(Bendigo and Adelaide Bank Ltd, ABN 11 068 049 178)* | **YES — Official Free PAT + Real-Time Webhooks** (`https://api.up.com.au/api/v1`, read-only for funds, personal-use beta) | Yes (ADI) | CSV, PDF + full JSON:API | Push only (instant) | **5 / 5 (Gold Standard)** | **#1 Recommended.** A\$0/mo fees, FCS \$250,000 government deposit guarantee (aggregated under Bendigo & Adelaide Bank). **Up Essentials Saver** (free 24 Aug 2026, own BSB & digital card) or **2Up** (PayID 8 Dec 2025, DD refs 23 Mar 2026) cleanly isolates house funds. |
| 2 | **CommBank (CBA)** | **No** (Developer APIs require approved business agreements; public CDR Product Reference API returns product rates/fees only) | Yes (ADI) | **CSV & PDF ONLY** (**New NetBank dropped OFX & QIF!**) | Push (spotty per-txn email; mostly statements/security) | **3 / 5** | Use Tier 2 CDR bridge (**BankSync** / **Redbark** / **PocketSmith**) for hands-free sync, OR Tier 3 Android/iOS push + first-class **CSV** import with running-balance composite hash dedup. |
| 3 | **Westpac** *(incl. subsidiaries St.George, Bank of Melbourne, BankSA)* | **No** (`quickstream.westpac.com.au` is a merchant payment gateway; public Open Banking Product API returns product info only) | Yes (ADI) | **CSV, OFX, QIF, QBO, PDF** (statements up to **7 years**) | **Instant Transaction Alert Emails + Daily Balance Emails + Push** | **4 / 5** | **Best legacy Big-4 for A\$0 non-API ingestion**: combine DKIM-verified instant alert emails + OFX (`<FITID>`) imports, OR connect via Tier 2 CDR bridge. |
| 4 | **NAB** | **No** (NAB Connect / Direct Link are corporate/business-only) | Yes (ADI) | **CSV, OFX, QIF, PDF** (~2-year export window) | **Instant Transaction Alert Emails + Daily Balance Emails + Push** | **4 / 5** | Strong A\$0 non-API option (DKIM-verified instant alert emails + OFX `<FITID>`), OR Tier 2 CDR bridge. |
| 5 | **ANZ & ANZ Plus** *(ABN 11005357522)* | **No** (Public APIs are CDR Product Data only; no retail personal token) | Yes (**both** ANZ & ANZ Plus are separate CDR Data Holders under ABN 11005357522) | ANZ Classic: **CSV, OFX, QIF, PDF** (~2-year cap); ANZ Plus: **CSV, PDF** | Push (limited per-txn email) | **3 / 5** | Use Tier 2 CDR bridge (**BankSync** / **Redbark** / **PocketSmith**), OR push + OFX/CSV import (use `occurrence_index` fallback when ANZ CSV omits running balance). |
| 6 | **Macquarie Bank** | **No** (CDR-only for consumer transaction data) | Yes (ADI) | **CSV, QIF, PDF** (no OFX) | Push (excellent real-time; minimal per-txn email) | **3.5 / 5** | High reliability on CDR bridges + clean real-time mobile push forwarding + CSV import. |
| 7 | **ING Australia** | **No** (CDR-only for consumer transaction data) | Yes (ADI) | **CSV, OFX, QIF, PDF** | Push (limited per-txn email) | **3 / 5** | Use Tier 2 CDR bridge, OR OFX (`<FITID>`) / CSV import. |
| 8 | **ubank** *(NAB-owned)* | **No** (Public endpoint `https://public.cdr-api.86400.com.au/cds-au/v1/banking/products` is CDR Product Data only) | Yes (ADI) | **CSV, PDF** | Push | **3 / 5** | Use Tier 2 CDR bridge, OR push + CSV import. |
| 9 | **Regional, Mutual & Mid-Tier ADIs** *(Bank Australia, Great Southern Bank, Bendigo Bank, Suncorp Bank [acquired by ANZ], BOQ / ME Bank [ME Go], HSBC Australia)* | **No** (Zero retail personal API tokens across all 7 institutions) | Yes (All Australian ADIs mandated from **1 July 2021**) | **CSV, PDF** (+ OFX/QIF at several; **Bendigo Bank** 18-month CSV/OFX cap; **Suncorp** eStatements back to **July 2013**) | Mostly Push (varies by mutual) | **3 / 5** | All covered as CDR Data Holders via **BankSync** / **Redbark** / **PocketSmith**, plus Tier 3 CSV/OFX/PDF import. |
| 10 | **Wise (Australia Accounts)** *(Wise Australia Pty Ltd)* | **Partial Exception!** Per Wise docs updated **10 Nov 2026**, read-only PATs CAN fetch balance statements ONLY for accounts based in **US, Canada, Australia, NZ, Singapore, Malaysia** (SCA / RSA private key signing may still apply) | **No** (ASIC AFSL holder, **NOT an ADI**) | API JSON, CSV, PDF | Email + Push | **2.5 / 5 (Niche)** | **Unsuitable as primary AU house bills account**: **NO FCS \$250,000 government deposit guarantee**, **NO BPAY**, **NO PayTo**. Useful only as secondary channel if international housemates transfer rent via Wise. |
| 11 | **Revolut Australia** | **No** (Explicitly states *"There's no public API for personal Revolut accounts"*; Business API requires business account; Open Banking API restricted to regulated TPPs) | Business CDR only | CSV, PDF | Push | **1.5 / 5** | Poor fit for domestic AU utilities/share-house management. |
| 12 | **PayPal Australia** | **Limited** (REST Transaction Search API v1 `developer.paypal.com/api/transaction-search/v1`; NVP TransactionSearch deprecated **Jan 2017**; requires REST app & merchant/business focus) | **No** | CSV, PDF | Email + Push | **1.5 / 5** | Not an AU bank account (no BSB/PayID/BPAY; fees on non-friends-and-family transfers). Secondary reimbursement proof only. |
| 13 | **Thriday / Airwallex / Zeller** | **Business-Only (ABN Required)** (Thriday = BaaS over Regional Australia Bank, A\$29.95–A\$119/mo; Airwallex = B2B API; Zeller = merchant/Xero feeds) | N/A (Commercial) | CSV / Xero feeds | App / Email | **0 / 5 (Disqualified)** | Require ABN and commercial entity registration; legally and operationally unsuitable for personal share houses. |
| 14 | **Starling Bank & Monzo** | **UK-Only** | UK Open Banking (NOT AU CDR) | N/A | N/A | **0 / 5 (Not in AU)** | Unavailable to Australian residents. Even Monzo's **Nov 2026** AUD currency wallet for UK customers lacks local AU BSB/account receiving details. |

> **Corporate Format Callout (MT940 / CAMT.053)**: SWIFT MT940 and ISO 20022 CAMT.053 statement exports exist in Australia **exclusively on corporate banking portals** (CommBiz, NAB Connect, Westpac Corporate) and are unavailable on retail share-house accounts. ShareHouse's file importer focuses on OFX/QFX, CSV, QIF, and PDF for Australian retail banks (retaining optional CAMT.053/MT940 extensibility for European deployments).

### 1.3 Matrix 19B — Third-Party Aggregators, CDR Bridges, Non-API Methods & Explicit Verified Exclusions

| # | Provider / Method | AU Bank Coverage | Mechanism & Regulatory Status | Personal / Self-Hosted Cost | Sync Cadence | API / Webhook Interface | Feasibility | Verdict & Architectural Action |
|---|---|---|---|---|---|---|---|---|
| 1 | **Up Bank Direct API** | Up Bank only | Official first-party PAT (read-only for funds) | **A\$0 / Free** | **Real-time (<5s)** webhooks + polling fallback | JSON:API REST + HMAC-SHA256 Webhooks | **5 / 5** | **Ship in Phase 1 (Tier 1 Primary).** |
| 2 | **BankSync** (`banksync.io`) | 100+ AU banks | **CDR Representative of Fiskil Pty Ltd** (ACCC regulated, Scenario 1(b)) | **A\$10/mo** (~US\$7/mo) Standard (5 banks, 14d trial); Starter US\$4/mo has NO API | Scheduled + delta push | REST (10 req/min) + **Standard Webhooks** (`whsec_`) + MCP | **4.5 / 5** | **Ship in Phase 2 (Tier 2 Budget CDR Bridge).** |
| 3 | **Redbark** (`redbark.com`) | 100+ AU banks | **CDR Representative of Fiskil (`ADRBNK000246`)**, CREST pentested, **pass-through zero warehousing** | **A\$19/mo** (A\$190/yr) Developer (Saver A\$12/mo; Pro A\$29/mo) | Live pass-through + webhooks | REST + **HMAC Webhooks** + **SimpleFIN** + CLI/MCP | **4.5 / 5** | **Ship in Phase 2 (Tier 2 Privacy-First CDR Bridge).** |
| 4 | **PocketSmith API v2** | 100+ AU banks | **CDR** via Basiq (pre-Aug 2026) / Mastercard Open Finance (post-Aug 2026) | **A\$14.95/mo** (~A\$9.99/mo annual) Foundation (Free = manual only) | Periodic bank feed sync | REST API v2 (`X-Developer-Key`, **polling-only**, no webhooks) | **3.5 / 5** | **Ship in Phase 2 (Tier 2 for existing PocketSmith users).** |
| 5 | **Lunch Flow** (`lunchflow.app`) | AU listed (53 countries) | Multi-aggregator upstream (Finicity/MX/etc. — **must verify per-bank CDR vs credential scraping**) | Low personal tier (~coffee/mo, 7d trial) | Daily / scheduled | REST API (`x-api-key`, polling) | **3 / 5** | **Compliance-Gated Caution:** Do NOT enable unless user confirms CDR/Mastercard Open Finance backend (never MX password entry). |
| 6 | **OFX / QFX / CSV / PDF Statement Importer** | **100% of AU banks** | Local file upload / `/share/sharehouse/bank_imports/` watch folder / emailed PDF | **A\$0 / Free** | Manual / monthly batch | Local parser + `<FITID>` / running-balance dedup | **4 / 5** | **Ship in Phase 1 (Mandatory Tier 3 Baseline).** |
| 7 | **DKIM-Verified Bank Alert Email Parser** | **Westpac, NAB, St.George** (limited others) | Bank-sent transaction emails → Stage 1 Email Pipeline | **A\$0 / Free** | **Near real-time** (sec–min) | IMAP / Graph / CF Worker (`verified_dkim_email`) | **3.5 / 5** | **Ship in Phase 1 (Tier 3 Zero-Cost Complement).** Mandatory SPF+DKIM+DMARC gate. |
| 8 | **Mobile Push Forwarding** *(Android HA Companion / iOS 27 Shortcuts)* | Any AU bank with mobile push | OS notification → HA `last_notification` sensor / HA Webhook | **A\$0 / Free** (external HTTPS optional for remote iOS) | **Real-time** (when phone online) | HA Sensor / Webhook (`tentative_push`) | **3.5 / 5** | **Ship in Phase 1 (Tier 3 Tentative Real-Time Trigger).** Reconcile against API/OFX/CSV. |
| 9 | **Direct ACCC CDR Accreditation** *(Unrestricted ADR / Sponsored Affiliate)* | 100+ AU banks | Direct ACCC-accredited CDR API | **A\$50,000–A\$100,000+/yr** + ASAE 3150 / SOC 2 + AFCA + CREST | On-demand | CDR REST APIs | **0 / 5 (Impossible)** | **Explicitly Excluded:** Legally & financially impossible for self-hosted OSS. |
| 10 | **B2B AU CDR ADRs** *(Basiq, Fiskil, SISS ACSISS, Mastercard Open Finance, Adatree, Yodlee, Salt Edge)* | 100+ AU banks | Commercial B2B ADR / enterprise aggregators | Commercial B2B contracts (**\$1,000s/mo**; Basiq sandbox `au-api.basiq.io` `AU00000` is test-only) | REST / Webhooks | B2B APIs | **0 / 5 (B2B Only)** | **Explicitly Excluded Directly:** Individuals cannot contract; access Fiskil lawfully via BankSync/Redbark instead. |
| 11 | **Frollo (Consumer App — "Frollo for You")** | 100+ AU banks | ACCC CDR ADR | A\$0 (consumer app) | Daily | **NONE** (walled garden: **NO API, PDF export only — not even CSV** as of Oct 2026) | **0 / 5 (Walled Garden)** | **Explicitly Excluded:** Zero machine-readable export or API for HA. |
| 12 | **Plaid** | **0 AU banks** | US, Canada, UK, 18 EU countries only (**AU = Identity Verification KYC only**) | N/A (\$1,000/mo prod min) | N/A | N/A | **0 / 5 (No AU)** | **Explicitly Excluded:** Zero Australian bank account/transaction support. |
| 13 | **SimpleFIN (Native Bridge)** | **0 native AU banks** | **US & Canada ONLY** (MX backend) | US\$1.50/mo (US\$15/yr) | Daily (24 req/day) | SimpleFIN REST protocol | **1 / 5 (Protocol Value Only)** | **Excluded natively for AU**, BUT implementing a generic `simplefin` client adapter in Phase 2 unlocks **Redbark's AU SimpleFIN-compatible CDR endpoint** + international US/CA users. |
| 14 | **GoCardless Bank Account Data** *(formerly Nordigen)* | **0 AU banks** | EU/UK only AND **permanently closed to new signups in July 2025** | Closed / Dead | N/A | N/A | **0 / 5 (Closed/No AU)** | **Explicitly Excluded:** Defunct for new self-hosters and non-AU. |
| 15 | **Akahu** | **0 AU banks** | **New Zealand ONLY** (free Personal Apps under NZ Customer and Product Data Act 2025) | A\$0 (NZ personal) | Real-time | REST + Webhooks | **0 / 5 (NZ Only)** | **Explicitly Excluded for AU** (optional future NZ pluggable adapter). |
| 16 | **Tiller & Lunch Money** | Tiller: **US only**; Lunch Money: **no native AU** | Yodlee (US) / Plaid / Finicity | Paid SaaS | Daily | Sheets / REST | **0 / 5 (No Native AU)** | **Explicitly Excluded:** AU Lunch Money users already rely on Lunch Flow or custom Up Bank scripts. |
| 17 | **Buxfer (Yodlee) & Screen-Scrapers** *(Playwright / Selenium)* | Most AU banks | **Credential-sharing / password scraping** (*"enter your online banking login information"*) | ~US\$7.99/mo or Free | Fragile (MFA breaks) | REST / Scraping | **0 / 5 (HARD PROHIBITION)** | **STRICTLY BANNED:** Violates **ASIC ePayments Code Clause 12.2** — forfeits user fraud indemnification. |

*(International extensibility note aligned with Survey 2: Non-Australian deployments can later attach **Enable Banking** [EU/UK free Restricted Production, 90–180d PSD2], **Akahu** [NZ], **Teller.io** [US], and native **SimpleFIN** [US/CA] to the identical `TransactionSource` interface without altering the AU core.)*

---

## 2. Australian Consumer Data Right (CDR) / Open Banking Deep Dive (F20)

### 2.1 Regulatory Architecture, Co-Regulators & 2026 Expansion

Australia's Open Banking regime operates under the *Competition and Consumer Act 2010* (Cth) and the **CDR Rules**, administered across three federal bodies:
- **ACCC (Australian Competition and Consumer Commission)**: Accredits Data Recipients, maintains the public **CDR Register** (`https://www.cdr.gov.au/find-a-provider`), runs the technical conformance test suite, and enforces statutory rules.
- **OAIC (Office of the Australian Information Commissioner)**: Enforces the statutory **CDR Privacy Safeguards**.
- **Treasury / Data Standards Body (DSB)**: Publishes the Consumer Data Standards (CDS) technical specifications.

**Sector Milestones**:
- **1 July 2021**: All Australian retail ADIs (Big 4, mid-tier banks, neobanks, mutuals) became mandatory CDR Data Holders.
- **13 July 2026**: **Non-bank lenders** entered CDR for product reference data.
- **9 November 2026**: **Non-bank lenders** entered CDR for live consumer data sharing.

**Why an Individual Self-Hoster Cannot Call Bank CDR APIs Directly**:
1. Bank CDR consumer-data endpoints require **mutual TLS (mTLS)** certificates and **Software Statement Assertions (SSAs)** issued strictly to entities registered on the ACCC CDR Register.
2. While consumers hold a statutory right to request their own data directly from their bank, direct consumer requests yield human-readable exports — **not** machine-readable CDR API credentials.
3. CDR consumer data sharing is strictly **read-only** (no payment initiation or funds transfer authority).

### 2.2 Evaluation of All 6 Official CDR Access Models

| # | CDR Access Model | Legal & Technical Requirements | Estimated Compliance Cost | Viability for Self-Hosted HA App |
|---|---|---|---|---|
| 1 | **Unrestricted Accredited Data Recipient (ADR)** | ACCC accreditation, Fit & Proper person assessment, Australian address for service, ASIC **RG 271** internal dispute resolution (IDR), **AFCA** external dispute resolution (EDR), adequate insurance, ACCC conformance test suite, independent **ASAE 3150** or **SOC 2** reasonable assurance report against Schedule 2 Parts 1 & 2 (renewed every 2 years + annual attestation + **CREST** penetration test). | **A\$50,000–A\$100,000+/year** (FinTech Australia estimate) | **Impossible** for individuals or open-source projects. |
| 2 | **Sponsored Affiliate** | Sponsored by an Unrestricted ADR; substitutes self-assessment/attestation for the initial independent ASAE 3150 audit, **but still requires** ACCC accreditation, CDR Policy, Fit & Proper checks, insurance, EDR/IDR, and a legal sponsorship contract. | Tens of thousands/year + corporate legal overhead | **Infeasible** for hobbyist/OSS add-ons. |
| 3 | **CDR Representative** *(CDR Rule 1.10AA)* | Unaccredited *business* appointed by a Principal ADR (e.g., Fiskil, Basiq, Adatree). The Principal collects data from the bank, hosts consent, and carries primary statutory liability (**CDR Rule 1.16A**). The Representative must satisfy Schedule 2 security controls (often independently CREST pentested) and contract with the Principal. | Commercial B2B setup (borne by commercial bridge provider, NOT the HA user) | **VIABLE VIA 2026 CONSUMER BRIDGES.** Under ACCC's *Third-party data sharing use cases guidance* (updated **27 January 2026**, **Scenario 1(b)**), a consumer connects their bank to a commercial CDR Representative (**BankSync** / **Redbark**) and directs it to forward their own data via REST/webhook to their self-hosted HA App — at which point the data lawfully exits the CDR regime into the consumer's own system. |
| 4 | **Trusted Adviser** | Statutorily restricted to regulated professionals (accountants, tax agents, financial advisers, lawyers, mortgage brokers). | N/A | **Not Applicable.** |
| 5 | **CDR Insight Disclosure** *(CDR Rules 1.7 & 1.10A(3))* | Permits disclosing narrow derived insights (confirm/deny/simple summary) outside CDR for prescribed purposes. | N/A | **Unsuitable** — cannot stream raw transaction ledgers. |
| 6 | **Consumer / Business Disclosure** *(e.g., SISS ACSISS)* | Commercial B2B workflow where an ADR collects consumer data and discloses it to an integrated business platform upon consumer direction. | B2B commercial pricing | **B2B Only** — not available to individual self-hosters. |

### 2.3 B2B-Only ADRs (Inaccessible Directly to Individuals)

ShareHouse explicitly excludes direct integration with commercial B2B ADRs because individual householders cannot sign enterprise agreements:
- **Basiq (Cuscal)**: Largest AU CDR ADR (>50% of CDR Representatives, >900,000 connections). Offers a free developer sandbox (`au-api.basiq.io`, test institution `AU00000`), but live production requires business onboarding and commercial contracts costing thousands of dollars/month (confirmed via `github.com/we-promise/sure/issues/36`).
- **Fiskil (`ADRBNK000246`)**: SOC 2-certified AU CDR ADR and Representative Principal powering both **Redbark** and **BankSync**; B2B commercial pricing only.
- **SISS Data Services (ACSISS)**, **Mastercard Open Finance / Finicity** (powers PocketSmith from August 2026), and **Adatree (Fat Zebra)**: Commercial enterprise B2B contracts only.

### 2.4 Tier 2 Personal-Use CDR Bridge Connector Specifications (Phase 2)

Every Tier 2 adapter emits `trust_level = "authoritative_api"`, stores API keys and webhook secrets exclusively in AES-256-GCM `/data/vault.db` (never plaintext `/data/options.json`), and tracks CDR Rule 4.14 12-month consent expiry.

#### 1. BankSync (`source_adapter: "banksync"`) — Best Budget AU CDR Bridge
- **Regulatory Status**: Registered **CDR Representative of Fiskil Pty Ltd** (ACCC regulated). Read-only bank-hosted OAuth/OTP consent; BankSync never sees internet-banking passwords.
- **Plan Requirement**: **Standard Plan A\$10/mo** (~US\$7/mo, 14-day free trial) — up to **5 bank connections**, **REST API (10 req/min rate limit)**, **Standard Webhooks**, and MCP server. *(Onboarding UI MUST display a clear warning that the US\$4/mo Starter plan is weekly sync only with **NO API or webhooks**.)*
- **Standard Webhooks Verification & Event Contract**:
  - **Required Headers**: `webhook-id`, `webhook-timestamp`, `webhook-signature`.
  - **Fail-Closed Verification Algorithm**:
    1. Parse integer Unix epoch `webhook-timestamp` and reject `abs(now_utc - ts) > 300 seconds` to prevent replay attacks; deduplicate `webhook-id` within a 300-second replay-protection cache (returning `200 OK` no-op for already-processed IDs).
    2. Read raw HTTP request bytes `raw_body` **before** JSON parsing.
    3. Strip the `whsec_` prefix from the vaulted webhook secret in `/data/vault.db` and Base64-decode it into raw HMAC key bytes.
    4. Construct the signed payload `f"{webhook_id}.{webhook_timestamp}.".encode("utf-8") + raw_body`, compute `HMAC-SHA256`, and Base64-encode the digest.
    5. Split space-delimited tokens in `webhook-signature` (supporting zero-downtime key rotation), match each `v1,<b64_sig>` entry against the expected Base64 digest using constant-time `hmac.compare_digest`, and return `401 Unauthorized` + security `AuditEvent` if none match.
  - **Events Handled**:
    - `transactions.delta`: Upsert and reconcile incremental transactions (`external_tx_id`, `dedup_hash`).
    - `balances.snapshot`: Update admin-only account balance telemetry.
    - `sync.completed`: Update `last_sync_at` watermark.
    - `sync.failed`: Emit HA diagnostic warning and inspect CDR consent expiry state.
    - `endpoint.test`: Respond `200 OK` during setup verification.
  - **Delivery, Listener Isolation & LAN Fallback**: BankSync retries `408`, `425`, `429`, and `5xx` with exponential backoff, **permanently disables** the endpoint on `410 Gone`, and **rejects private/localhost webhook URLs** (requires public `https://` via Nabu Casa / Cloudflare Tunnel / TLS reverse proxy routed to ShareHouse's opt-in external listener `:8098`, which defaults to `ports: {"8098/tcp": null}` disabled in [`specs/config.yaml`](../specs/config.yaml) and **unconditionally strips/ignores all `X-Remote-User-*` headers**, authenticating webhooks strictly via vaulted HMAC secrets). On LAN-only HA installs, ShareHouse automatically falls back to REST polling capped strictly below `10 req/min`.

#### 2. Redbark (`source_adapter: "redbark"` OR `"simplefin"`) — Best Privacy-First AU CDR Bridge
- **Regulatory Status**: Registered **CDR Representative of Fiskil Pty Ltd (`ADRBNK000246`)**, independently **CREST penetration-tested**, operating a **zero-storage pass-through architecture** (proxies live transaction data from the bank to the user's destination without warehousing historical transactions). Covers 100+ AU banks.
- **Plan Requirement**: **Developer Plan A\$19/mo (A\$190/yr)** (Saver A\$12/mo / A\$119.99/yr; Professional A\$29/mo / A\$290/yr).
- **Dual Integration Paths**:
  - **Native Redbark REST + HMAC Webhooks**: Public `https://` endpoint on opt-in `:8098` (`ports: {"8098/tcp": null}` disabled by default; strips/ignores all `X-Remote-User-*` headers) verified via constant-time `hmac.compare_digest` HMAC-SHA256 signature over raw body bytes, with automatic live pass-through REST polling fallback for LAN-only HA hosts. Also supports CLI and MCP tooling.
  - **SimpleFIN Protocol Compatibility (`source_adapter: "simplefin"`)**: Redbark exposes a **SimpleFIN-compatible endpoint**. Building ShareHouse's generic `simplefin` adapter simultaneously unlocks Redbark for 100+ Australian CDR banks AND native SimpleFIN Bridge for US/Canada households.

#### 3. PocketSmith API v2 (`source_adapter: "pocketsmith"`) — Best for Existing PocketSmith Subscribers
- **Regulatory Status**: Uses **Basiq** CDR feeds for connections created **prior to August 2026**, and **Mastercard Open Finance** CDR feeds for connections created **from August 2026 onward**.
- **Plan Requirement**: **Foundation Plan A\$14.95/mo** (~A\$9.99/mo billed annually; Flourish A\$24.95/mo; Fortune A\$39.95/mo; Free tier is manual-only with zero automatic feeds).
- **API Contract**: `GET https://api.pocketsmith.com/v2/transactions/...`, authenticated via `X-Developer-Key` (or OAuth token) vaulted in `/data/vault.db`, returning paginated JSON (`payee`, signed `amount`, `date`, `note`, `memo`, `labels`). **Polling-only (no webhooks)**; handle `403`, `404`, and `422` cleanly. Also offers an MCP server.
- **Field-Preservation Caveat**: Implementations must verify per bank whether PocketSmith's transaction normalizer preserves full 280-char NPP/Osko memos and BPAY CRNs on post-August 2026 Mastercard Open Finance feeds, falling back to subset-sum matching when truncated.

#### 4. Lunch Flow (`lunchflow.app`) — Compliance-Gated Caution
- Personal bank-sync bridge ("less than a coffee/mo", 7-day trial) offering a polling REST API (`x-api-key`) and listing Australia among 53 countries.
- **Mandatory Compliance Guardrail**: Because Lunch Flow aggregates multiple upstream providers (Finicity/Mastercard, MX, etc.), ShareHouse MUST display a **blocking compliance gate** before enabling any AU Lunch Flow connection, requiring the admin to confirm that their specific Australian bank authenticates exclusively via **regulated CDR / Mastercard Open Finance OAuth** and NEVER enters banking login passwords into an MX screen-scraping flow (see [Section 4.1](#41-hard-architectural--legal-prohibition-of-screen-scraping)).

### 2.5 CDR Rule 4.14 — 12-Month Consent Lifecycle & HA Renewal Reminders

Under **CDR Rule 4.14**, the statutory maximum ongoing data-sharing consent duration is **12 months**. Upon expiry, the Australian bank automatically revokes the ADR's access token, causing silent sync cessation or `sync.failed` webhooks.

ShareHouse tracks every CDR-backed `bank_connections` record with:
- `cdr_consent_granted_at` (ISO 8601 UTC)
- `cdr_consent_expires_at` (ISO 8601 UTC; defaults to `granted_at + 365 days` if not reported upstream)
- `cdr_renewal_url` (provider re-authorisation URL)
- `last_consent_reminder_stage` (`null` | `"30d"` | `"14d"` | `"7d"` | `"1d"` | `"expired"`)

**Daily Consent Watchdog (`APScheduler` at 09:00 house local timezone)**:
1. Evaluates `days_remaining = (cdr_consent_expires_at.date() - today_utc).days`.
2. At **30 days** (`severity: "info"`), **14 days** (`severity: "info"`), **7 days** (`severity: "warning"`), **1 day** (`severity: "critical"`), and **0 days / expired** (`severity: "critical"`), fires Home Assistant custom event **`sharehouse_cdr_consent_expiring`** via Supervisor Core API (`POST http://supervisor/core/api/events/sharehouse_cdr_consent_expiring`), aligned with [`docs/03-ha-addon-platform-architecture.md`](./03-ha-addon-platform-architecture.md):
   ```json
   {
     "bank_connection_id": "conn_banksync_cba_01",
     "provider": "banksync",
     "institution_name": "CommBank",
     "account_label": "House Bills Account",
     "expires_at": "2027-04-01T00:00:00Z",
     "days_remaining": 7,
     "reauth_url": "https://banksync.io/australia/open-banking-api",
     "severity": "warning"
   }
   ```
   *(Runtime Note: At runtime, `reauth_url` carries the exact provider-supplied CDR consent renewal URL stored on `bank_connections.cdr_renewal_url` for the connected bridge.)*
3. Dispatches an HA Companion App actionable notification strictly to `admin` housemates using canonical Action IDs (`SH_<DOMAIN>_<ENTITY_ID>_<ACTION>`, max 3 actions for Android compatibility; callback handler verifies `event.context.user_id` belongs to an `admin`):
   - `URI` (`"Open Renewal"`, opens `reauth_url` in browser — HA Companion App requires `"action": "URI"` for external URL launch)
   - `SH_CDR_<CONN_ID>_RENEW` (admin server-side callback marking CDR consent renewed after re-authentication)
   - `SH_CDR_<CONN_ID>_SNOOZE` (snoozes notification for 72 hours while retaining the Ingress UI banner)

---

## 3. Tier 1 Native Up Bank API v1 Connector & Dedicated House Account Guide (F21)

### 3.1 Security, Licensing & Encrypted PAT Storage

- **Base URL & Official Spec**: `https://api.up.com.au/api/v1` · OpenAPI 3 spec: `https://github.com/up-banking/api/blob/master/v1/openapi.json` · Docs: `https://developer.up.com.au/`.
- **Licensing Status**: Official, **A\$0 / Free**, labelled "beta" and licensed for **personal use only** — fully aligned with a self-hosted Home Assistant App where the account holder generates and supplies their own Personal Access Token (PAT).
- **Read-Only Funds Guarantee**: The Up Bank API contains **zero** payment initiation, transfer, PayID, BPAY, or card-control endpoints. A PAT can read accounts, balances, transactions, and receipt attachments, and can mutate only non-financial metadata (categories, tags) and webhook registrations. Compromising a PAT cannot steal funds, though transaction privacy still mandates vault encryption and strict single-account scoping.
- **PAT Provisioning & Storage**:
  - Generated inside the Up mobile app (*Swipe right → Data Sharing → Personal Access Token → Generate a token*, configurable expiry) or at `https://api.up.com.au`.
  - Sent on every API call as `Authorization: Bearer up:yeah:<secret>`.
  - Stored strictly inside ShareHouse's **AES-256-GCM encrypted `/data/vault.db`** ([`docs/04-security-privacy-and-auth.md`](./04-security-privacy-and-auth.md)) — **NEVER** written to plaintext `/data/options.json`, NEVER returned in API GET responses, and masked as `up:yeah:****` in UI logs.
- **Runtime Client**: Implemented via async `httpx` (or typed PyPI client `jcwillox/up-bank-api`) inside ShareHouse's FastAPI/asyncio process, adding ~0 MB extra container overhead and keeping idle memory well inside the `≤ 120 MB` Raspberry Pi 4 / HA Green budget.

### 3.2 Complete Up Bank API v1 Endpoint Contract

| Endpoint | HTTP Method | Key Query Parameters / Body | ShareHouse Usage |
|---|---|---|---|
| `/accounts` | `GET` | `filter[accountType]` ∈ `{SAVER, TRANSACTIONAL, HOME_LOAN}`; `filter[ownershipType]` ∈ `{INDIVIDUAL, JOINT}`; `page[size] <= 100` | Onboarding PAT validation & single-account selector (Everyday / Essentials Saver / 2Up). |
| `/accounts/{id}` | `GET` | — | Account metadata & balance refresh (`balance.valueInBaseUnits`). |
| `/accounts/{accountId}/transactions` | `GET` | `filter[status]` ∈ `{HELD, SETTLED}`; `filter[since]`, `filter[until]` (ISO 8601); `page[size] <= 100`; `page[after]`, `page[before]` | **Primary scoped sync endpoint** — structurally prevents fetching transactions from the head tenant's unrelated personal accounts. |
| `/transactions` | `GET` | Same as above | Disabled in single-account mode; admin diagnostics only if multi-account mode is explicitly enabled. |
| `/transactions/{id}` | `GET` | — | Hydrate full JSON:API transaction upon `TRANSACTION_CREATED` / `TRANSACTION_SETTLED` webhook; `404` confirms `DELETED` during polling overlap sweeps. |
| `/categories`, `/categories/{id}` | `GET` | — | Optional category mapping telemetry. |
| `/transactions/{id}/relationships/category` | `PATCH` | `{data: {type: "categories", id: "..."}}` | Optional opt-in write-back (disabled by default). |
| `/tags`, `/transactions/{id}/relationships/tags` | `GET` / `POST` / `DELETE` | `{data: [{type: "tags", id: "sharehouse-matched"}]}` | Optional opt-in tagging of reconciled house transactions inside Up app. |
| `/attachments`, `/attachments/{id}` | `GET` | — | Retrieve receipt photos attached in Up app. **Critical**: `fileURL` is a short-lived signed URL — download bytes immediately into `/data/attachments/` if enabled; never persist `fileURL`. |
| `/webhooks` | `GET` / `POST` | `POST`: `{data: {attributes: {url, description}}}` | Pre-check active webhook count (**max 10 webhooks per PAT**). Capture `secretKey` **once only** on creation response and immediately encrypt in `/data/vault.db`. |
| `/webhooks/{id}` | `GET` / `DELETE` | — | Rotate or clean up webhook registration on disconnect or external URL change. |
| `/webhooks/{id}/ping` | `POST` | — | End-to-end public HTTPS reachability & HMAC verification test in onboarding wizard. |
| `/webhooks/{id}/logs` | `GET` | — | Surface failed delivery logs in the HA Ingress troubleshooting drawer. |

### 3.3 Critical Up API Parsing, Encoding & Pagination Invariants

1. **Exact 64-Bit Integer Money Parsing**:
   - Up returns `{currencyCode: "AUD", value: "-142.50", valueInBaseUnits: -14250}`.
   - ALWAYS consume `valueInBaseUnits` (exact signed int64 cents); NEVER parse floating-point `value`.
   - Event mapping:
     - `valueInBaseUnits > 0` → `direction = "credit"`, `amount_cents = valueInBaseUnits`
     - `valueInBaseUnits < 0` → `direction = "debit"`, `amount_cents = abs(valueInBaseUnits)`
     - `valueInBaseUnits == 0` (e.g., `$0.00` card verification pre-auth) → log and skip (never emit invalid `amount_cents == 0` onto the `BankTransactionEvent` bus).
2. **Full 280-Char NPP/Osko Memo Preservation**:
   - Map `attributes.description` → `counterparty_name`, preserve full `attributes.message` (Up's 280-character ISO 20022 NPP/Osko remittance text including emojis) into `osko_reference` and `description`, and retain `attributes.rawText` in `raw_text`.
3. **`%2B` Timezone URL-Encoding Gotcha**:
   - Australian ISO 8601 offsets contain a literal `+` (`+10:00` AEST, `+11:00` AEDT, `+09:30` ACST, `+08:00` AWST).
   - Interpolating `?filter[since]=2026-04-01T00:00:00+10:00` directly into a URL string causes HTTP URL decoders to interpret `+` as a space, triggering **`HTTP 400 Bad Request`** from Up Bank.
   - **Mandatory Rule**: Always convert filter timestamps to UTC `Z` (e.g., `2026-03-31T14:00:00Z`) OR pass query dictionaries through `httpx` `params={...}` / `urllib.parse.urlencode` so `+` is strictly encoded as `%2B`.
4. **Opaque Cursor Pagination**:
   - Follow `links.next` / `links.prev` (`page[after]` / `page[before]`, `page[size] = 100`) until `links.next` is `null` or the sync watermark is reached.

### 3.4 Idempotent Transaction State Machine (`HELD` → `SETTLED` → `DELETED`)

Card pre-authorisations, international FX charges, and pending Direct Debits enter Up as `HELD` and may later settle at a **different final amount** (e.g., fuel pre-auth `A$150.00` settling at `A$68.40`) or disappear completely (`TRANSACTION_DELETED`).

```mermaid
stateDiagram-v2
    [*] --> HELD : "TRANSACTION_CREATED (status=HELD) or Poll finds HELD"
    [*] --> SETTLED : "TRANSACTION_CREATED (status=SETTLED, e.g. Osko) or Poll finds SETTLED"
    HELD --> HELD : "Duplicate webhook or poll re-read (idempotent no-op)"
    HELD --> SETTLED : "TRANSACTION_SETTLED or Poll sees SETTLED (update amount_cents + settled_at)"
    HELD --> DELETED : "TRANSACTION_DELETED or Poll 404 on prior HELD id (tombstone)"
    SETTLED --> SETTLED : "Duplicate webhook or poll re-read (idempotent no-op)"
    SETTLED --> DELETED : "TRANSACTION_DELETED (rare reversal -> tombstone + admin HITL)"
```

- **Idempotency & Ledger Safety**:
  - Key every Up transaction strictly by `external_tx_id = up_transaction_id` (UUID) and `dedup_hash = SHA256(f"up_api|{account_id}|{up_transaction_id}")`.
  - Maintain a 7-day idempotency cache of processed `webhookEvent.id` values so retried deliveries return `200 OK` immediately as no-ops.
  - Because `HELD` debit amounts can mutate prior to settlement, **never post final immutable double-entry ledger settlements on `HELD` debits**; surface `HELD` as a visible pending hold and finalize settlement upon `SETTLED`. (Incoming Osko/PayID credits clear near-instantly as `SETTLED`.)
  - On `TRANSACTION_DELETED`, **do NOT call `GET /transactions/{id}` expecting `200 OK`** (Up removes the deleted resource); mark the local row `status = "DELETED"` directly from `relationships.transaction.data.id`.

### 3.5 Real-Time Webhook Verification & Automatic LAN Polling Fallback

#### Real-Time Webhook Ingestion (Public HTTPS Available)
1. **Network Boundary & Header Isolation**: Exposed strictly on ShareHouse's opt-in external listener `:8098` (`ports: {"8098/tcp": null}` — disabled by default per [`specs/config.yaml`](../specs/config.yaml) and `PROJECT.md § Interface Contract #1`) at `POST /api/v1/webhooks/up-bank` (supporting optional `connection_id` query parameter for multi-connection households) behind Nabu Casa, Cloudflare Tunnel, or TLS reverse proxy — **NEVER** exposing HA Ingress `:8099` ([`docs/04-security-privacy-and-auth.md`](./04-security-privacy-and-auth.md)). Listener `:8098` **unconditionally strips and ignores all `X-Remote-User-*` headers**, authenticating inbound bank webhooks exclusively via per-connection vaulted HMAC secrets (and interactive external portal sessions exclusively via independent passkey/invite/session auth).
2. **Fail-Closed HMAC-SHA256 Verification**:
   ```python
   import hashlib
   import hmac

   def verify_up_signature(secret_key: str, raw_body: bytes, header_sig: str | None) -> bool:
       if not header_sig:
           return False
       expected = hmac.new(secret_key.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
       return hmac.compare_digest(expected, header_sig.strip().lower())
   ```
   - Read raw HTTP body bytes **before** JSON deserialization.
   - Missing or mismatched `X-Up-Authenticity-Signature` returns `401 Unauthorized`, writes a security `AuditEvent`, and drops the payload.
3. **Fast-Ack & Scoped Async Hydration**:
   - Acknowledge `200 OK` within `< 500 ms` (preventing Up retry storms) after enqueueing `(connection_id, webhook_event_id, event_type, transaction_id)` onto the internal asyncio worker queue.
   - Worker handles `PING` (updates `last_webhook_ping_at`), `TRANSACTION_DELETED` (transitions local row to `DELETED`), and `TRANSACTION_CREATED`/`TRANSACTION_SETTLED` (fetches `GET /transactions/{transaction_id}`, enforces `relationships.account.data.id == bound_account_id` to **drop events from any non-bound personal account**, normalizes to `BankTransactionEvent`, and publishes to the bus).
4. **10-Webhook Quota Guard**: Before calling `POST /webhooks`, inspect `GET /webhooks`. If 10 webhooks already exist on the PAT and none match ShareHouse's URL, surface an actionable UI error listing existing webhook descriptions so the user can delete a stale webhook rather than hitting an opaque `422`.

#### Automatic Polling Fallback (LAN-Only / CGNAT Home Assistant Installs)
Up Bank webhooks (like BankSync and Redbark) require a publicly reachable `https://` URL and reject private/loopback IPs.
- **Activation**: Automatically engaged when no public HTTPS URL is configured, if `/webhooks/{id}/ping` fails, AND as a daily safety-net sweep even when webhooks are healthy.
- **Polling Window**: Default every **10 minutes** (configurable `5–60 min`) calling `GET /accounts/{bound_account_id}/transactions?filter[since]=<last_sync_utc - 48h>&page[size]=100`. The 48-hour overlap guarantees capturing `HELD → SETTLED` transitions and final FX/pre-auth amounts. For any locally stored `HELD` transaction older than 48 hours absent from the poll, issue a targeted `GET /transactions/{id}`; if `404 Not Found`, transition to `DELETED`.
- **Dynamic Rate-Limit & HTTP Error Matrix**:
  - `X-RateLimit-Remaining <= 10`: Dynamically double poll interval (up to 30 min) until quota replenishes.
  - `400 Bad Request`: Log query serialization error (check `%2B` encoding; do not hot-loop retry).
  - `401 Unauthorized`: PAT expired or revoked in Up app → pause adapter, mark `AUTH_EXPIRED`, emit HA Persistent Notification prompting PAT rotation.
  - `404 Not Found`: Unknown resource or deleted `HELD` transaction.
  - `422 Unprocessable Entity`: Validation error or 10-webhook quota reached.
  - `429 Too Many Requests`: Honor `Retry-After` if present, else exponential backoff with jitter (`5s → 10s → 20s → ... → 300s`).
  - `5xx`: Retryable exponential backoff with circuit breaker after 5 consecutive failures.

### 3.6 Recommended Dedicated Share-House Account Setup Guide (Up Bank 2025–2026)

| Up Bank Account Type | Own BSB & Account #? | Receive External PayID / BSB? | Utility BECS Direct Debit / PayTo? | Card Included? | Monthly Fee & FCS Guarantee | Best Share-House Use Case |
|---|---|---|---|---|---|---|
| **Up Everyday** (`TRANSACTIONAL`, `INDIVIDUAL`) | **Yes** | **Yes** (PayID + BSB/Acct) | **Yes** (BPAY, DD, PayTo) | Physical + Digital Debit Mastercard | **A\$0/mo**; FCS \$250,000 (Bendigo & Adelaide Bank) | Head tenant opens a fresh Up account dedicated exclusively to the share house (100% isolated). |
| **Up Essentials Saver** *(Free to all Up customers from **24 August 2026**)* | **Yes** | **Yes** (own BSB/Acct) | **Yes** (dedicated bill-management account) | **Digital-only Debit Mastercard** | **A\$0/mo**; FCS \$250,000 | **BEST OPTION for existing Up users.** Isolates all house rent/bills from personal Up Everyday spend in 60 seconds with zero personal leak risk. |
| **2Up Joint Account** (`ownershipType: JOINT`) | **Yes** | **Yes** (**2Up PayID launched 8 Dec 2025**) | **Yes** (**Direct Debit references surfaced 23 Mar 2026**) | Joint cards | **A\$0/mo**; FCS \$250,000 per person | Two co-head-tenants / leaseholders jointly administering house bills. |
| **Standard Up Saver** (`SAVER`, up to 50) | **NO** | **NO** (internal transfers only) | **NO** (BECS Direct Debit rejected; outbound BPAY only) | **NO** | A\$0/mo | **DO NOT USE as house receiving account.** Setup wizard explicitly blocks/warns against binding a standard Saver. |

#### 5-Step Up Bank Share-House Onboarding Checklist
1. **Provision an Isolated Account**: Open a free A\$0 Up account, or activate **Up Essentials Saver** / **2Up** inside an existing Up app. Confirm it exposes its own BSB & Account Number.
2. **Register a House PayID**: Link the dedicated house email (e.g., `42maple.bills@gmail.com`) or mobile PayID to Up Everyday / 2Up so housemates verify the recipient name before sending.
3. **Publish Memo Convention**: Share the PayID and structured tag format (`SH-2026-04-RENT`, `SH-2026-04-ELEC`; full 280 characters preserved via NPP/Osko).
4. **Generate & Vault PAT**: In Up app (*Swipe right → Data Sharing → Personal Access Token → Generate a token*), paste into ShareHouse's Ingress Banking Wizard (encrypted immediately into `/data/vault.db`).
5. **Bind Single `account_id` & Sync Mode**: Bind strictly the dedicated house `account_id` (`account_mode = "DEDICATED_HOUSE"`), then choose **Real-Time Webhooks** (validated via `POST /webhooks/{id}/ping`) or **Automatic LAN Polling** (zero port forwarding).

---

## 4. Hard Screen-Scraping Prohibition & Tier 3 Zero-Cost Non-API Ingestion (F22)

### 4.1 Hard Architectural & Legal Prohibition of Screen-Scraping

ShareHouse enforces an **unconditional architectural ban** on bank screen-scraping, headless browser bank logins (Playwright/Selenium), and credential-sharing aggregators (e.g., Buxfer/Yodlee retail password login). This rule rests on three verified pillars:

1. **ASIC ePayments Code (June 2022, Clause 12.2) — Fraud-Indemnification Forfeiture**:
   - Subscribed to by CommBank, NAB, Westpac, ANZ, HSBC, PayPal, and most Australian retail banks (incorporated contractually into retail account Terms & Conditions).
   - Clause 12.2 strictly prohibits account holders from voluntarily disclosing passcodes/passwords to any third party.
   - If a consumer hands internet-banking login credentials to a screen-scraper or credential-sharing aggregator and the bank establishes on the **balance of probabilities** that disclosure contributed to an unauthorised transaction, **the consumer forfeits bank fraud reimbursement and bears the full loss**.
2. **Australian Government & Treasury Policy Trajectory**:
   - Australian Treasury's **August 2023** discussion paper and Assistant Treasurer **Stephen Jones's August 2024** policy directive formally labelled bank screen-scraping *"fundamentally unsafe"* and directed Treasury to advise on a formal statutory ban where CDR is viable.
3. **Operational Fragility & Account Lockout Risk**:
   - Australian banks enforce mandatory SMS/app-push MFA, behavioural bot detection, and anti-automation telemetry. Headless Playwright scrapers break silently on minor HTML changes and trigger automated fraud locks on the head tenant's live bank account.

**Concrete Architectural Enforcement**:
- Zero UI inputs, database columns, or vault schemas exist for retail internet-banking usernames, passwords, or PINs.
- `BankTransactionEvent.source_adapter` strictly enumerates approved adapters; any `"screen_scraper"` or `"yodlee_credentials"` value fails Draft 2020-12 JSON Schema validation.
- Any optional multi-aggregator bridge (such as Lunch Flow) triggers a blocking user confirmation screen forbidding credential/MX password flows.

### 4.2 Tier 3A — Mandatory Zero-Cost Universal Statement Importer (OFX / QFX / CSV / QIF / PDF)

Every ShareHouse instance ships with an offline, zero-cost statement importer covering **100% of Australian banks** (`trust_level = "authoritative_file"`, `status = "SETTLED"`).

#### Intake Channels
1. **Local Watch Folder**: `/share/sharehouse/bank_imports/` (mounted via modern 2026 object syntax `map: [{type: share, read_only: false, path: /share}]` in [`specs/config.yaml`](../specs/config.yaml)). House admins drop exports via Samba/SMB, Syncthing, or SCP; a 60-second scanner (or inotify watcher) validates file headers, ingests idempotently, and moves files to `processed/` (or `failed/` with an error sidecar JSON).
2. **Email-Forwarded Monthly Statements**: Routed from [`docs/05-email-ingestion-and-bill-parsing.md`](./05-email-ingestion-and-bill-parsing.md) when an allowlisted housemate forwards a monthly CSV or PDF eStatement.
3. **HA Ingress Drag-and-Drop UI (`:8099`)**: Interactive upload with automatic AU bank preset detection, dry-run row preview, duplicate count banner, and per-row error quarantine (never silently aborts valid rows).

#### Format Support & Licensing Compliance

| Format | `source_adapter` | AU Retail Bank Support | Deduplication Key | Parsing & Integrity Rules |
|---|---|---|---|---|
| **OFX / QFX** *(Preferred Offline)* | `ofx_import` | **Westpac** (incl. St.George/BoM/BankSA + QBO), **ANZ** (Classic), **NAB**, **ING**, **Bendigo Bank** (18-mo cap). **Dropped by CommBank new NetBank!** | Bank-assigned unique `<FITID>`: `SHA256("ofx_import\|{account_id}\|{fitid}")` | Pure-Python SGML/XML parser (`ofxtools`/`ofxparse`). Convert decimal amounts via `Decimal` → int64 `*_cents` (zero floats). |
| **CSV** *(Universal First-Class)* | `csv_import` | **100% of AU banks** (mandatory primary offline format for **CommBank new NetBank**, Macquarie, ubank, ANZ Plus, Up) | **Running-balance composite hash** (with `occurrence_index` fallback — [Section 5.3](#53-running-balance-composite-hash-deduplication-csv--pdf)) | 7 built-in AU bank auto-detection presets + custom column mapper persisted in SQLite. Strict UTF-8 (preserving NPP emojis) + `charset-normalizer` fallback. |
| **QIF** *(Legacy Secondary)* | `csv_import` *(normalized file import)* | Westpac, ANZ, NAB, Macquarie, ING | Running-balance / `occurrence_index` composite hash (no `<FITID>`) | Ambiguous `DD/MM/YY` vs `MM/DD/YY`: default strictly to Australian `DD/MM/YYYY` with mandatory UI date-order confirmation preview. |
| **PDF eStatements** *(Historical Fallback)* | `pdf_import` | **100% of AU banks** (7 years at CBA/Westpac; back to July 2013 at Suncorp) | Running-balance composite hash + **Closing-Balance Math Gate** | Decrypt in memory via **`pikepdf` (MPL-2.0)** using `/data/vault.db` PDF passwords; extract digital tables via **`pdfplumber` (MIT)**; render image-only/scanned PDF pages via **`pypdfium2` (Apache-2.0)** prior to optional serialized 1-thread Tesseract 5 OCR fallback (≤ 300 DPI) — **explicitly excluding AGPL-3.0 `PyMuPDF` (`fitz`)**. **Mandatory Math Gate**: `opening_balance_cents + SUM(credits) - SUM(debits) == closing_balance_cents`. Any mismatch degrades the batch to `trust_level = "unverified_quarantine"` and routes to Admin HITL with the exact cent delta. |
| **MT940 / CAMT.053** | *(Corporate / EU Only)* | **Unavailable on AU retail accounts** (CommBiz, NAB Connect, Westpac Corporate only) | `<AcctSvcrRef>` / `:61:` ref | Documented as corporate-only in Australia. |

#### Built-In Australian Bank CSV Auto-Detection Presets

| Bank Preset (`bank_preset`) | Date Format | Amount Layout | Running Balance Column? | AU-Specific Parsing Quirks |
|---|---|---|---|---|
| **CommBank (`cba_netbank_csv`)** | `DD/MM/YYYY` | Single signed column (`-45.00` / `+250.00`) | **Yes** (4th col) | Classic & new NetBank CSVs frequently omit headers (`Date,Amount,Description,Balance`) and export **reverse-chronological**; auto-detect headerless 4-column layout and reverse to oldest-first before computing `occurrence_index`. |
| **Westpac / St.George / BoM / BankSA (`westpac_csv`)** | `DD/MM/YYYY` | Separate `Debit Amount` & `Credit Amount` | **Yes** (`Balance`) | Includes `Bank Account`, `Narrative`, `Categories`, `Serial`; preserve full `Narrative` for NPP/BPAY extraction. |
| **ANZ Classic & ANZ Plus (`anz_csv`)** | `DD/MM/YYYY` | Single signed column | Often **No** | Automatically falls back to `running_balance_token = "NONE"` + oldest-first `occurrence_index` composite hash. |
| **NAB (`nab_csv`)** | `DD MMM YY` (e.g., `04 Dec 26`) | Single signed column | **Yes** (`Balance`) | Combines `Transaction Details`, `Transaction Type`, `Merchant Name`. |
| **Macquarie (`macquarie_csv`)** | `DD MMM YYYY` | Separate `Debit` & `Credit` (or signed) | **Yes** (`Balance`) | Preserves both `Original Description` and `Details`. |
| **ING Australia (`ing_csv`)** | `DD/MM/YYYY` | Separate `Credit` & `Debit` | **Yes** (`Balance`) | Strips `$`/commas via `Decimal`; handles blank opposite column. |
| **Up Bank CSV (`up_csv`)** | ISO 8601 `Time` (`YYYY-MM-DDTHH:MM:SS+10:00`) | Signed `Total (AUD)` | Optional | Preserves UTF-8 emojis and full 280-char NPP memos in `Description`/`Payee`. |

### 4.3 Tier 3B — DKIM/SPF/DMARC-Verified Bank Alert Emails

- **Verified Australian Bank Support**:
  - **Supported (Instant Transaction + Daily Balance Emails)**: **Westpac**, **NAB**, and **St.George** (plus Bank of Melbourne and BankSA on Westpac infrastructure).
  - **Not Viable for Per-Transaction Email Alerts**: **CommBank, ANZ, Macquarie, ING, and Up Bank** deliver real-time transaction alerts primarily via **mobile app push notifications** (limiting email to monthly eStatements and security notices).
- **Stage 1 Email Pipeline Integration**: Flows directly through ShareHouse's Email Ingestion Pipeline ([`docs/05-email-ingestion-and-bill-parsing.md`](./05-email-ingestion-and-bill-parsing.md)) under `email_class = "BANK_TRANSACTION_ALERT"`. Zero banking credentials are shared.
- **Mandatory Anti-Spoofing Cryptographic Gate** (defending against Australian fake-bank phishing & spoofed PayID scams):
  1. **PayID Direct-Email Hard Reject**: Per Australian Payments Plus (`auspayplus.com.au/solutions/payid-faqs`), **PayID itself NEVER sends emails directly**. Any email whose sender or display name purports to be "PayID" (e.g., `"PayID Payment Received: $450.00"`) is immediately flagged as a spoof attempt.
  2. **Strict Sender-Domain Allowlist**: Envelope/Header `From:` domain MUST exactly match the configured allowlisted bank alert domain (never display-name or substring matching).
  3. **Triple SMTP Authentication (`Authentication-Results`)**: Stage 1 MUST verify all three:
     - `spf=pass`
     - `dkim=pass` with `header.d=` aligned to the allowlisted bank domain
     - `dmarc=pass`
  4. **Fail-Closed Quarantine**: Any email failing ANY of rules (1)–(3) — including manually forwarded bank alerts whose forwarding broke SPF/DKIM alignment — MUST be emitted with:
     - `source_adapter = "email_alert"`
     - `trust_level = "unverified_quarantine"`
     - `status = "PENDING_TENTATIVE"`
     - `visibility_scope = "PRIVATE_QUARANTINE"`
     - Locked from auto-reconciliation and surfaced in Admin HITL with an explicit `"Unverified / Potential Spoofed Bank Alert"` security banner.
  5. **Verified Alert Output**: Stage 1 MUST always populate `email_auth` on every `email_alert` event (whenever `email_auth` is provided as an object on `verified_dkim_email`, Invariant I8 strictly enforces `spf == "pass"`, `dkim == "pass"`, and `dmarc == "pass"`). Emails passing all three cryptographic checks emit `trust_level = "verified_dkim_email"`, `status = "PENDING_TENTATIVE"`, and `settled_at = null` (schema-enforced by Invariants I2b & I3), with `visibility_scope = "PRIVATE_QUARANTINE"` fail-closed by default on `MIXED_PERSONAL` accounts (DB-trigger enforced in `specs/schema.sql`) and `visibility_scope = "SHARED_HOUSE"` permitted only on `DEDICATED_HOUSE` / house-attributed accounts, awaiting automatic ±3-day upgrade by an authoritative API/file transaction ([Section 5.4](#54-cross-source-3d-upgrade--deduplication-engine)) or reconciliation confirmation.

### 4.4 Tier 3C — Mobile Push Notification Forwarding (`tentative_push`)

For zero-cost real-time alerts on push-only banks (CommBank, ANZ, Macquarie, ING, Up without webhooks):

1. **Android — Home Assistant Companion App (`sensor.<device>_last_notification`)**:
   - Uses the built-in HA Companion App notification sensor (`https://companion.home-assistant.io/docs/core/sensors/`).
   - **Mandatory Privacy & Battery Package Allowlist**: Admins MUST restrict the Companion App's **Notification Allowlist** exclusively to banking app package IDs so private SMS, WhatsApp messages, and 2FA OTP codes are never transmitted to Home Assistant's recorder DB:
     - `au.com.up.money` (Up Bank)
     - `com.commbank.netbank` (CommBank)
     - `org.westpac.bank` (Westpac)
     - `au.com.nab.mobile` (NAB)
     - `com.anz.android.gomoney` (ANZ)
     - `com.macquarie.mobilebanking` (Macquarie)
     - `au.com.ingdirect.android` (ING Australia)
   - An HA Automation triggers on `sensor.<device>_last_notification`, verifies `package` against the allowlist, and forwards `{package, title, text, timestamp, device_id}` into ShareHouse via the authenticated transport contract below, emitting `source_adapter = "android_notification"`.
2. **iOS — Apple Shortcuts + HA Webhook**:
   - **iOS 27 (2026 Breakthrough)**: Apple added Personal Automation triggers on **application notifications** inside Shortcuts, enabling an iOS Shortcut to read a banking app's notification body and run `Get Contents of URL` (`POST` JSON) to HA Core's native webhook trigger `https://<ha-url>/api/webhook/<webhook_id>` (`local_only: false`; requires Nabu Casa / Cloudflare Tunnel / HTTPS reverse proxy when away from LAN), whose HA Automation forwards the allowlisted payload into ShareHouse as `source_adapter = "ios_shortcut"`.
   - **Legacy iOS (iOS 17–26) Limitation**: Apple Wallet *Transaction* triggers fire **exclusively on Apple Pay card taps** — they completely miss incoming PayID/Osko rent transfers, BPAY payments, and Direct Debits. Onboarding UI explicitly flags this limitation for pre-iOS 27 users.
3. **Authenticated Transport & Listener Boundary (LAN-Safe Default)**:
   - **Primary Transport (LAN-Only Default — Works with `:8098` Disabled)**: HA Automations (Android `last_notification` and iOS 27 HA Webhook automations) publish `{package, title, text, timestamp, device_id, token}` to MQTT command topic `sharehouse/banking/mobile_push` over `services: ["mqtt:want"]`. Delivery is authenticated by Home Assistant's Mosquitto broker credentials **and** verified by ShareHouse against a per-device HMAC/shared token vaulted in AES-256-GCM `/data/vault.db` (zero exposed add-on ports).
   - **Secondary Transport (Opt-In `:8098` Webhook)**: When external listener `:8098` (`ports: {"8098/tcp": null}`) is explicitly enabled, an HA `rest_command` or direct iOS Shortcut may call `POST /api/v1/banking/mobile-push` on `:8098` requiring `Authorization: Bearer <vaulted_push_token>` (vaulted in `/data/vault.db`, compared with constant-time `hmac.compare_digest`). Listener `:8098` unconditionally strips/ignores all `X-Remote-User-*` headers, and mobile push ingestion **NEVER** connects to or bypasses `:8099` Ingress `X-Remote-User-Id` fail-closed authentication.
4. **Strict `tentative_push` Trust Semantics**:
   - Notification text is routinely truncated (dropping 280-char NPP memos or BPAY CRNs), missed when phones are offline/doze-killed, and vulnerable to silent bank app copy changes.
   - Therefore, ALL mobile push events are schema-constrained (Invariants I2 & I3) to `trust_level = "tentative_push"`, `status ∈ {"PENDING_TENTATIVE", "HELD"}` (NEVER `SETTLED`), `settled_at = null`, and `visibility_scope = "PRIVATE_QUARANTINE"` until matched and upgraded by an authoritative API or OFX/CSV import within `±3 days` or confirmed by an admin.

---

## 5. Pluggable `TransactionSource` Bus, Schema & Reconciliation Engine (F23)

### 5.1 Pluggable `TransactionSource` Architecture & Capability Matrix

Every Tier 1, Tier 2, Tier 3, and future international banking adapter implements a single Python 3.12+ abstract contract (`sharehouse/banking/base.py`):

```python
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class AdapterTier(StrEnum):
    TIER_1_DIRECT_API = "tier_1_direct_api"
    TIER_2_CDR_BRIDGE = "tier_2_cdr_bridge"
    TIER_3_NON_API = "tier_3_non_api"
    INTL_OPEN_BANKING = "intl_open_banking"


class AdapterCapability(StrEnum):
    REALTIME_WEBHOOKS = "realtime_webhooks"
    INCREMENTAL_POLL = "incremental_poll"
    HISTORICAL_BACKFILL = "historical_backfill"
    BATCH_FILE_IMPORT = "batch_file_import"
    CONSENT_EXPIRY_TRACKING = "consent_expiry_tracking"
    PENDING_HELD_LIFECYCLE = "pending_held_lifecycle"
    RUNNING_BALANCE_PROVIDED = "running_balance_provided"
    FULL_280_CHAR_NPP_MEMO = "full_280_char_npp_memo"
    BPAY_FIELDS_STRUCTURED = "bpay_fields_structured"
    ZERO_COST = "zero_cost"


@dataclass(frozen=True)
class SyncCursor:
    opaque_token: str | None = None
    last_occurred_at: datetime | None = None
    high_watermark_id: str | None = None


@dataclass(frozen=True)
class ConsentStatus:
    connection_id: str
    institution_name: str
    consent_expires_at: datetime | None
    days_remaining: int | None
    requires_reauth: bool
    reauth_url: str | None = None


class TransactionSource(ABC):
    adapter_id: str                       # Exact BankTransactionEvent.source_adapter enum value
    tier: AdapterTier
    default_trust_level: str              # Exact BankTransactionEvent.trust_level enum value
    capabilities: frozenset[AdapterCapability]

    @abstractmethod
    async def health_check(self) -> dict[str, str]:
        """Verify upstream auth/connectivity without mutating state."""

    @abstractmethod
    async def list_accounts(self) -> list[dict]:
        """Return discoverable external accounts (id, display_name, account_type, ownership_type)."""

    async def fetch_transactions(
        self,
        account_id: str,
        cursor: SyncCursor | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[dict], SyncCursor]:
        """Incremental pull normalized to BankTransactionEvent dicts."""
        raise NotImplementedError(f"{self.adapter_id} does not support polling")

    async def parse_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> list[dict]:
        """Verify HMAC / Standard Webhooks signature BEFORE JSON parsing; raise WebhookSignatureError on mismatch."""
        raise NotImplementedError(f"{self.adapter_id} does not support webhooks")

    async def parse_file(
        self,
        account_id: str,
        filename: str,
        content: bytes,
        preset: str | None = None,
    ) -> list[dict]:
        """Parse OFX/QFX/CSV/PDF file into deduplicated BankTransactionEvent dicts."""
        raise NotImplementedError(f"{self.adapter_id} does not support file import")

    async def check_consent_status(self) -> ConsentStatus | None:
        """Return CDR Rule 4.14 (12-month) or PSD2 (90-180d) consent lifecycle metadata if applicable."""
        return None
```

#### Adapter Capability Matrix (Tiers 1–3 + International Extensibility)

| `source_adapter` | Tier | Default `trust_level` | Cost | Push / Poll | Consent Expiry | `HELD` Lifecycle | 280-Char NPP Memo | Scope & Notes |
|---|---|---|---|---|---|---|---|---|
| **`up_api`** | Tier 1 (AU) | `authoritative_api` | **A\$0** | HMAC Webhooks + LAN Poll | PAT expiry tracked | Yes (`HELD`/`SETTLED`/`DELETED`) | **Yes** | Dedicated Up Everyday, Up Essentials Saver (Aug 2026), 2Up (Dec 2025 PayID). |
| **`banksync`** | Tier 2 (AU CDR) | `authoritative_api` | A\$10/mo | Standard Webhooks + 10 rpm REST | **12-mo CDR Rule 4.14** | Provider-dependent | Yes (CDR fields) | Fiskil CDR Rep; 5 banks on Standard plan. |
| **`redbark`** | Tier 2 (AU CDR) | `authoritative_api` | A\$19/mo | HMAC Webhooks + Live Pass-Through REST | **12-mo CDR Rule 4.14** | Provider-dependent | Yes (CDR fields) | Fiskil CDR Rep (`ADRBNK000246`), zero warehousing, also exposes SimpleFIN. |
| **`pocketsmith`** | Tier 2 (AU CDR) | `authoritative_api` | A\$14.95/mo | Polling-only REST v2 | **12-mo CDR Rule 4.14** | Partial | Verify post-Aug 2026 Mastercard CDR | Basiq (pre-Aug 2026) / Mastercard Open Finance (post-Aug 2026). |
| **`simplefin`** | Tier 2 / Intl | `authoritative_api` | US\$1.50/mo (or Redbark) | Polling (24 req/day) | Provider-dependent | No | Partial | Unlocks Redbark's AU SimpleFIN bridge + US/CA native users. |
| **`ofx_import`** | Tier 3 (AU \$0) | `authoritative_file` | **A\$0** | Watch folder / UI batch | No | No | Yes (`<MEMO>`) | Bulletproof `<FITID>` dedup; Westpac/ANZ/NAB/ING/Bendigo (dropped by CBA). |
| **`csv_import`** | Tier 3 (AU \$0) | `authoritative_file` | **A\$0** | Watch folder / UI batch | No | No | Yes (bank-dependent) | Mandatory universal baseline (incl. CBA); 7 AU presets + running-balance hash. |
| **`pdf_import`** | Tier 3 (AU \$0) | `authoritative_file` | **A\$0** | Watch folder / Email / UI | No | No | Yes | `pikepdf` (MPL-2.0) + `pdfplumber` (MIT) + `pypdfium2` (Apache-2.0) + closing-balance math gate (excludes AGPL `PyMuPDF`). |
| **`email_alert`** | Tier 3 (AU \$0) | `verified_dkim_email` / `unverified_quarantine` | **A\$0** | IMAP / Graph / CF Worker | No | Tentative only | Partial | Westpac, NAB, St.George; strict SPF+DKIM+DMARC `pass` + bank allowlist. |
| **`android_notification`** | Tier 3 (AU \$0) | `tentative_push` | **A\$0** | HA Companion `last_notification` | No | Tentative only | Often truncated | Strict Android package allowlist; upgraded within ±3d. |
| **`ios_shortcut`** | Tier 3 (AU \$0) | `tentative_push` | **A\$0** | iOS 27 Shortcuts Webhook | No | Tentative only | Often truncated | External HTTPS needed away from LAN; upgraded within ±3d. |
| *Intl Plugins (Phase 2+)*: **Enable Banking** (EU/UK free Restricted Prod), **Akahu** (NZ free Personal App), **Teller.io** (US free dev tier) | Intl Open Banking | `authoritative_api` | \$0 | Poll / Webhooks | Enable Banking: 90–180d PSD2 | Provider-dependent | N/A (SEPA/ACH) | Same `TransactionSource` ABC; **excludes GoCardless BAD (closed Jul 2025) & Plaid (\$1k/mo, no AU)**. |

---

### 5.2 Unified `BankTransactionEvent` Bus Contract

The canonical machine-readable contract lives at [`specs/bank-transaction-event.schema.json`](../specs/bank-transaction-event.schema.json) (`"$schema": "https://json-schema.org/draft/2020-12/schema"`, `"additionalProperties": false`).

- **21 Required Fields**: `schema_version`, `event_id` (UUID), `external_tx_id` (nullable provider ID or `<FITID>`), `dedup_hash` (`^[0-9a-f]{64}$`), `source_adapter` (11 exact enum values), `trust_level` (5 exact enum values), `status` (`HELD`|`PENDING_TENTATIVE`|`SETTLED`|`DELETED`), `account_id`, `direction` (`credit`|`debit`), `amount_cents` (int64 `1..9223372036854775807`), `currency` (ISO 4217 `^[A-Z]{3}$`), `occurred_at` (ISO 8601 UTC), `settled_at` (nullable ISO 8601 UTC), `running_balance_cents` (nullable signed int64), `counterparty_name` (nullable), `description` (string ≤1024 chars preserving 280-char NPP memos), `payment_rail` (8 exact enum values), `bpay_biller_code` (nullable `^[0-9]{3,10}$` — 3–10 numeric digits per AusPayPlus, typically 4–6 digits e.g. Telstra `755`, matching M3 [`specs/bill-extraction.schema.json`](../specs/bill-extraction.schema.json)), `bpay_crn` (nullable `^[0-9]{2,20}$`), `osko_reference` (nullable ≤280 chars), `visibility_scope` (`PRIVATE_QUARANTINE`|`SHARED_HOUSE`, default `"PRIVATE_QUARANTINE"`).
- **6 Optional Structured Metadata Fields**: `payid_hint`, `raw_text`, `occurrence_index` (default `0`), `email_auth` (`{sender_domain, spf, dkim, dmarc, dkim_domain?, message_id?}`), `upgraded_from_event_id` (UUID), `source_metadata` (bounded adapter telemetry, `maxProperties: 32`).
- **8 Cross-Field `allOf` / `if` / `then` Security & Accounting Invariants (I1–I8)**:
  - **I1**: `trust_level == "unverified_quarantine"` ⇒ `visibility_scope == "PRIVATE_QUARANTINE"` AND `status ∈ {"PENDING_TENTATIVE", "HELD"}`.
  - **I2**: Split into **I2a** (`trust_level == "tentative_push"` ⇒ `status ∈ {"PENDING_TENTATIVE", "HELD"}` AND `visibility_scope == "PRIVATE_QUARANTINE"`) and **I2b** (`trust_level == "verified_dkim_email"` ⇒ `status ∈ {"PENDING_TENTATIVE", "HELD"}`, with `visibility_scope` defaulting fail-closed to `"PRIVATE_QUARANTINE"` on `MIXED_PERSONAL` accounts via schema default + DB-level trigger enforcement, while permitting `"SHARED_HOUSE"` on `DEDICATED_HOUSE` / house-attributed accounts). Neither mobile push alerts nor DKIM-verified alert emails can self-certify as `SETTLED`/`DELETED`.
  - **I3 (Settled-Timestamp Rule)**: `status ∈ {"HELD", "PENDING_TENTATIVE"}` ⇒ `settled_at` MUST be `null`; `status == "SETTLED"` accepts a UTC ISO 8601 timestamp string or `null` (e.g., date-only AU CSV/PDF/SimpleFIN feeds that omit a separate settlement timestamp) per Contract #3.
  - **I4–I7**: Strict `source_adapter` ↔ `trust_level` compatibility (e.g., `email_alert` cannot claim `authoritative_api`; `android_notification` cannot claim `verified_dkim_email`).
  - **I8 (Fail-Closed DKIM Proof)**: `email_auth` is optional at the 21-field Contract #3 wire level (may be omitted or `null`), while whenever `trust_level == "verified_dkim_email"` AND `email_auth` is provided as an object it MUST enforce `spf == "pass"`, `dkim == "pass"`, AND `dmarc == "pass"` (and Stage 1 email-alert ingestion always populates and verifies SPF/DKIM/DMARC before emitting `verified_dkim_email`).

#### Valid Bus Payload Examples (Empirically Verified Against Draft 2020-12 Schema)

**1. Up Bank `HELD` → `SETTLED` BPAY Outflow (Same `external_tx_id` & `dedup_hash` for Idempotent Upsert)**:
```json
{
  "schema_version": "1.0.0",
  "event_id": "11111111-1111-4111-8111-111111111102",
  "external_tx_id": "up-tx-9a8b7c6d-1234-4567-89ab-cdef01234567",
  "dedup_hash": "3b8a780148b0d1c94adf65514c1685554806bef7196f82076453c0641a8db2c0",
  "source_adapter": "up_api",
  "trust_level": "authoritative_api",
  "status": "SETTLED",
  "account_id": "acct_up_essentials_01",
  "direction": "debit",
  "amount_cents": 18450,
  "currency": "AUD",
  "occurred_at": "2026-04-12T04:15:22Z",
  "settled_at": "2026-04-13T01:02:00Z",
  "running_balance_cents": 142310,
  "counterparty_name": "Origin Energy Electricity",
  "description": "BPAY Origin Energy Electricity Biller 12345 CRN 100048291048",
  "payment_rail": "bpay",
  "bpay_biller_code": "12345",
  "bpay_crn": "100048291048",
  "osko_reference": null,
  "visibility_scope": "SHARED_HOUSE"
}
```

**2. BankSync CDR `transactions.delta` Inflow Upgrading a Prior Tentative Push**:
```json
{
  "schema_version": "1.0.0",
  "event_id": "22222222-2222-4222-8222-222222222201",
  "external_tx_id": "bs_cdr_tx_00481922",
  "dedup_hash": "4441104f0f368d6bfb30357cb72a0922de03fb7f7a3ed4406b91dff1c58da401",
  "source_adapter": "banksync",
  "trust_level": "authoritative_api",
  "status": "SETTLED",
  "account_id": "acct_cba_house_01",
  "direction": "credit",
  "amount_cents": 42300,
  "currency": "AUD",
  "occurred_at": "2026-04-01T00:12:45Z",
  "settled_at": "2026-04-01T00:13:02Z",
  "running_balance_cents": 192300,
  "counterparty_name": "ALICE SMITH",
  "description": "Fast Transfer From ALICE SMITH SH-2026-04-RENT SH-2026-04-ELEC SH-2026-04-NET",
  "payment_rail": "npp_osko",
  "bpay_biller_code": null,
  "bpay_crn": null,
  "osko_reference": "SH-2026-04-RENT SH-2026-04-ELEC SH-2026-04-NET",
  "visibility_scope": "PRIVATE_QUARANTINE",
  "upgraded_from_event_id": "66666666-6666-4666-8666-666666666601",
  "source_metadata": {
    "webhook_event_type": "transactions.delta",
    "cdr_consent_id": "cdr_fiskil_991"
  }
}
```

**3. Spoofed Unverified PayID Email (Schema-Locked to `PRIVATE_QUARANTINE` + `PENDING_TENTATIVE`)**:
```json
{
  "schema_version": "1.0.0",
  "event_id": "55555555-5555-4555-8555-555555555501",
  "external_tx_id": null,
  "dedup_hash": "bb2b9c5b53a66c9d11ca841b6e1095755d6ed4dd1e87d4976870f8903b0b696c",
  "source_adapter": "email_alert",
  "trust_level": "unverified_quarantine",
  "status": "PENDING_TENTATIVE",
  "account_id": "acct_westpac_house_01",
  "direction": "credit",
  "amount_cents": 45000,
  "currency": "AUD",
  "occurred_at": "2026-04-03T06:45:00Z",
  "settled_at": null,
  "running_balance_cents": null,
  "counterparty_name": "PayID Notification Service",
  "description": "PayID Payment Received URGENT",
  "payment_rail": "payid",
  "bpay_biller_code": null,
  "bpay_crn": null,
  "osko_reference": null,
  "visibility_scope": "PRIVATE_QUARANTINE",
  "email_auth": {
    "sender_domain": "payid-alerts-secure.example",
    "spf": "fail",
    "dkim": "fail",
    "dmarc": "fail",
    "dkim_domain": null,
    "message_id": "<spoof-991@payid-alerts-secure.example>"
  }
}
```
*(Additional full examples for Up `HELD`, Up `DELETED`, CommBank CSV Duplicate Rent #1 & #2, and DKIM-verified Westpac Alert Email are embedded directly inside `examples[]` in [`specs/bank-transaction-event.schema.json`](../specs/bank-transaction-event.schema.json).)*

#### Adversarial Payloads Strictly Rejected by the Schema
| Rejected Mutation | Violated Rule |
|---|---|
| `trust_level ∈ {"unverified_quarantine", "tentative_push"}` with `visibility_scope: "SHARED_HOUSE"` (plus `verified_dkim_email` + `SHARED_HOUSE` on a `MIXED_PERSONAL` account in SQLite) | Invariants I1 / I2a & Mixed-Account DB Trigger |
| `trust_level ∈ {"unverified_quarantine", "tentative_push", "verified_dkim_email"}` with `status: "SETTLED"` or `"DELETED"` | Invariants I1 / I2a / I2b |
| `status ∈ {"HELD", "PENDING_TENTATIVE"}` with non-null `settled_at` | Invariant I3 |
| `source_adapter: "email_alert"` with `trust_level: "authoritative_api"` (or any adapter/trust mismatch) | Invariants I4–I7 |
| `trust_level: "verified_dkim_email"` with `email_auth` object containing `spf`/`dkim`/`dmarc != "pass"` | Fail-Closed Invariant I8 |
| `amount_cents: 0`, `-500`, `184.50` (IEEE 754 float), `true` (bool), or `>= 2^63` overflow | `type: "integer"`, `minimum: 1`, `maximum` |
| `bpay_biller_code: "12"` (2 digits) or `"12345678901"` (11 digits) | `pattern: "^[0-9]{3,10}$"` |
| `source_metadata` containing `> 32` keys | `maxProperties: 32` |
| `dedup_hash: "ABC123"` (non-64 lowercase hex), non-UTC `+10:00` timestamp, or `source_adapter: "screen_scraper"` | `pattern` / `enum` |
| Missing any of the 21 required fields or undeclared root key (`extra_field: 1`) | `required` / `additionalProperties: false` |

---

### 5.3 Running-Balance Composite Hash Deduplication (CSV / PDF)

#### Failure Mode Solved
On CommBank's new NetBank (which dropped OFX `<FITID>`), if Alice and Bob both transfer `A$250.00` on `2026-04-01` with generic memo `"Rent"`, a naive `SHA256(date | amount | description)` collapses both rows into one digest and **silently drops Bob's \$250 rent payment**.

#### Canonical Deduplication Formulas
1. **Authoritative API & OFX/QFX (`external_tx_id` present)**:
   $$\texttt{dedup\_hash} = \text{SHA256}\big(\texttt{"\{source\_adapter\}|\{account\_id\}|\{external\_tx\_id\}"}\big)$$
2. **CSV / PDF Statement Rows (no stable `<FITID>`)**:
   $$\texttt{dedup\_hash} = \text{SHA256}\big(\texttt{"\{account\_id\}|\{iso\_date\}|\{signed\_cents\}|\{normalized\_desc\}|\{running\_balance\_token\}|\{occurrence\_index\}"}\big)$$
   - `iso_date`: Posting date in `YYYY-MM-DD` (converting AU `DD/MM/YYYY`).
   - `signed_cents`: `str(amount_cents)` for `credit`, `str(-amount_cents)` for `debit`.
   - `normalized_desc`: NFKC Unicode normalization → strip control & zero-width chars (`[\u200b\ufeff\x00-\x1f\x7f]`) → collapse internal whitespace to single ASCII space → `.casefold()`, preserving punctuation (`-`, `[`, `]`, `/`) so tags like `sh-2026-04-elec` survive intact.
   - `running_balance_token`: `str(running_balance_cents)` when present (e.g., `"125000"`), or literal `"NONE"` when the bank CSV omits running balances (e.g., certain ANZ exports).
   - `occurrence_index`: Zero-based intra-day counter over **chronologically ordered (oldest-first)** rows keyed on `(account_id, iso_date, signed_cents, normalized_desc, running_balance_token)`. Reverse-chronological CSVs (like CommBank NetBank) MUST be reversed to oldest-first prior to hashing.
3. **Bank Alert Emails (`email_alert`)**:
   $$\texttt{dedup\_hash} = \text{SHA256}\big(\texttt{"email\_alert|\{account\_id\}|\{message\_id\}"}\big)$$
   - `message_id`: Trimmed RFC 5322 `email_auth.message_id` header (e.g., `"<alert-20260402-001@westpac.com.au>"`), falling back deterministically to `f"imap:{imap_uidvalidity}:{imap_uid}"` only if an upstream mail server omits `Message-ID`.
4. **Mobile Push Notifications (`android_notification`, `ios_shortcut`)**:
   $$\texttt{dedup\_hash} = \text{SHA256}\big(\texttt{"\{source\_adapter\}|\{account\_id\}|\{occurred\_at\_utc\_sec\}|\{signed\_cents\}|\{normalized\_desc\}"}\big)$$
   - `occurred_at_utc_sec`: Timestamp normalized to UTC second precision (`YYYY-MM-DDTHH:MM:SSZ`), preventing duplicate ingestion when a notification listener retries delivery.

#### Reference Python Implementation
```python
from datetime import datetime, timezone
import hashlib
import re
import unicodedata


def normalize_description(text: str) -> str:
    s = unicodedata.normalize("NFKC", text)
    s = re.sub(r"[\u200b\ufeff\x00-\x1f\x7f]", "", s)
    return re.sub(r"\s+", " ", s.strip()).casefold()


def compute_api_dedup_hash(source_adapter: str, account_id: str, external_tx_id: str) -> str:
    canonical = f"{source_adapter.strip()}|{account_id.strip()}|{external_tx_id.strip()}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_file_dedup_hashes(
    account_id: str,
    chronological_rows: list[dict],
) -> list[tuple[str, int]]:
    """
    chronological_rows: oldest-first rows containing:
      iso_date ('YYYY-MM-DD'), direction ('credit'|'debit'),
      amount_cents (int > 0), description (str), running_balance_cents (int | None).
    Returns list of (dedup_hash, occurrence_index).
    """
    counts: dict[tuple[str, str, str, str, str], int] = {}
    out: list[tuple[str, int]] = []
    acct = account_id.strip()
    for row in chronological_rows:
        signed_cents = row["amount_cents"] if row["direction"] == "credit" else -row["amount_cents"]
        norm_desc = normalize_description(row["description"])
        bal_token = "NONE" if row["running_balance_cents"] is None else str(row["running_balance_cents"])
        key = (acct, row["iso_date"], str(signed_cents), norm_desc, bal_token)
        occ_idx = counts.get(key, 0)
        counts[key] = occ_idx + 1
        canonical = f"{key[0]}|{key[1]}|{key[2]}|{key[3]}|{key[4]}|{occ_idx}"
        out.append((hashlib.sha256(canonical.encode("utf-8")).hexdigest(), occ_idx))
    return out


def compute_alert_dedup_hash(account_id: str, message_id: str) -> str:
    """Canonical dedup_hash for email_alert events keyed on email_auth.message_id."""
    canonical = f"email_alert|{account_id.strip()}|{message_id.strip()}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_mobile_push_dedup_hash(
    source_adapter: str,
    account_id: str,
    occurred_at_utc: str,
    direction: str,
    amount_cents: int,
    description: str,
) -> str:
    """Canonical dedup_hash for android_notification / ios_shortcut events."""
    signed_cents = amount_cents if direction == "credit" else -amount_cents
    norm_desc = normalize_description(description)
    dt = datetime.fromisoformat(occurred_at_utc.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp missing timezone offset: {occurred_at_utc!r}")
    ts_sec = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    canonical = f"{source_adapter.strip()}|{account_id.strip()}|{ts_sec}|{signed_cents}|{norm_desc}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
```

#### Proof of Distinctness & Re-Import Idempotency
- **Scenario A (With Running Balance — CommBank CSV)**:
  - Row 1 (`running_balance_cents = 125000`): `"acct_cba_house_01|2026-04-01|25000|rent|125000|0"` → `33291f1f...85e59`.
  - Row 2 (`running_balance_cents = 150000`): `"acct_cba_house_01|2026-04-01|25000|rent|150000|0"` → `bd19f46b...4e8fc`.
  - Distinct digests preserve both housemates' rent; re-importing the same or overlapping 30-day export produces bit-identical hashes → `UNIQUE(dedup_hash)` yields **100% idempotency**.
- **Scenario B (Without Running Balance — ANZ CSV / Minimal PDF)**:
  - Row 1 (`bal_token = "NONE"`, `occurrence_index = 0`) vs Row 2 (`bal_token = "NONE"`, `occurrence_index = 1`) produce strictly distinct digests and remain 100% idempotent on re-import.
  - **Mid-Day Boundary Caveat**: When `running_balance_cents is None` AND a user uploads a partial mid-day CSV followed later by an end-of-day CSV where the bank reorders same-day entries, rows on `iso_date == previous_import.max_date` hitting a balance-less collision are flagged for 1-click Admin HITL review.
- **Scenario C (Bank Alert Emails — Westpac DKIM & Spoofed PayID)**:
  - Westpac DKIM (`examples[6]`): `"email_alert|acct_westpac_house_01|<alert-20260402-001@westpac.com.au>"` → `141b9208...647f55`.
  - Spoofed PayID (`examples[7]` & §5.2 inline #3): `"email_alert|acct_westpac_house_01|<spoof-991@payid-alerts-secure.example>"` → `bb2b9c5b...0b696c`.

---

### 5.4 Cross-Source `±3d` Upgrade & Deduplication Engine

#### Trust-Tier Precedence Hierarchy

| Rank | `trust_level` | Upgrade Engine Role | Ledger Posting Authority |
|---|---|---|---|
| **4** | `authoritative_api` | Upgrades Ranks 1–2; upserts same-source `external_tx_id` (`HELD` → `SETTLED` → `DELETED`) | **Authoritative** (posts immutable `JournalEntry`) |
| **3** | `authoritative_file` | Upgrades Ranks 1–2; never fuzzy-merges same-source file rows (keyed strictly by `dedup_hash`) | **Authoritative** (posts immutable `JournalEntry`) |
| **2** | `verified_dkim_email` | Upgrades Rank 1; upgraded by Ranks 3–4 | **Tentative Hold only** (awaits Rank 3–4 or admin confirmation) |
| **1** | `tentative_push` | Upgraded by Ranks 2–4 | **Tentative Hold only** (awaits Rank 3–4 or admin confirmation) |
| **0** | `unverified_quarantine` | **Isolated** — NEVER participates in auto-upgrade or auto-reconciliation | **Zero** (locked in `PRIVATE_QUARANTINE`) |

#### Exact Matching & Anti-Double-Posting Algorithm
1. **Hard Predicates** (incoming authoritative event `A`, candidate tentative event `T`):
   - `A.trust_level in {"authoritative_api", "authoritative_file"}` AND **`A.status == "SETTLED"`** (NEVER upgrade tentative events into `DELETED` or `HELD` authoritative events).
   - `T.trust_level in {"verified_dkim_email", "tentative_push"}`, `T.status in {"PENDING_TENTATIVE", "HELD"}`, and `T.superseded_by_event_id is None` (strict **1-to-1 consumption invariant**; Rank 0 `unverified_quarantine` strictly excluded).
   - Exact equality on `(account_id, direction, amount_cents, currency)`.
   - **UTC-Normalized Time Window (`±72h` Exact vs Date-Only `±3` UTC Calendar Days)**:
     - Parse EVERY `occurred_at` strictly via `datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)` so AEST (`+10:00`), AEDT (`+11:00`), and UTC timestamps compare identically in UTC.
     - When `A.source_adapter not in {"csv_import", "pdf_import"}` (both events carry intra-day timestamps): enforce strict **`abs((a_dt - t_dt).total_seconds()) <= 72 * 3600`** (`72h 0m 0s` matches; `72h 0m 1s` and `95h 58m` DO NOT match).
     - ONLY when `A.source_adapter in {"csv_import", "pdf_import"}` (date-only file imports normalized to `00:00:00Z`): enforce UTC calendar-day window **`abs((a_dt.date() - t_dt.date()).days) <= 3`** (`4` days NEVER matches).
2. **Reference Similarity (`ref_similarity(A, T) ∈ [0.0, 1.0]`)**:
   - Returns `1.0` immediately on matching non-null `(bpay_biller_code, bpay_crn)` OR shared `SH-YYYY-MM-CAT` tag.
   - Otherwise strips banking boilerplate stopwords (`osko`, `payid`, `payment`, `from`, `to`, `transfer`, `direct`, `credit`, `debit`, `fast`, `received`, `deposit`, `you`, `bank`, `alert`) and computes:
     $$\text{ref\_similarity} = \min\!\Big(1.0,\; \max\big(\text{Jaccard}(A, T),\; 0.85 \cdot \text{Containment}(T \subseteq A),\; \text{SeqMatch}(\text{counterparty}_A, \text{counterparty}_T)\big)\Big)$$
   - Thresholds: `>= 0.40` for `verified_dkim_email`; `>= 0.25` for `tentative_push` (or empty-token fallback ONLY when strictly 1 candidate exists on both sides within `±24h` / `±1d`).
3. **Global 1-to-1 Bipartite Pair Scoring & Symmetric Ambiguity Protection**:
   - Collect **all** eligible candidate edges `(a_id, t_id, score, abs_delta_s)` across the entire batch before making any assignment (eliminating input-order dependence).
   - Run **symmetric ambiguity detection** BEFORE greedy assignment:
     - If any authoritative event `a_id` has `≥ 2` competing tentative candidates within `epsilon = 0.05` of its best score → record `(a_id, competing_t_ids)` in `ambiguous` and exclude `a_id` from auto-upgrade.
     - If any tentative event `t_id` has `≥ 2` competing authoritative candidates within `epsilon = 0.05` of its best score (e.g., 1 generic `"Rent"` email competing equally against both Alice's and Bob's `$250.00` transfers) → record `(t_id, competing_a_ids)` in `ambiguous` and exclude `t_id` from auto-upgrade.
   - Sort all remaining unambiguous edges globally by `(-score, abs_delta_s, a_id, t_id)` and greedily assign 1-to-1 (`used_a`, `used_t`) so a higher-scoring match (`Bob sim = 1.0`) ALWAYS beats a lower-scoring match (`Alice sim = 0.425`) regardless of batch input order `[Alice, Bob]` vs `[Bob, Alice]`.
4. **Atomic SQLite `BEGIN IMMEDIATE` Commit & Reverse-Arrival Order**:
   - Inside one transaction, set `A.upgraded_from_event_id = T.event_id`, `T.superseded_by_event_id = A.event_id`, convert `T`'s tentative hold into the single settled `JournalEntry`, and emit `sharehouse_payment_confirmed`. Because `T` never posted a settled `JournalEntry`, **double-posting is structurally impossible**.
   - If a delayed `email_alert` or offline-phone `tentative_push` arrives *after* `A` was already settled, the reverse check marks `T` as `SUPERSEDED_NOOP` (no downgrade, no duplicate).
   - *(Persistence Note: `superseded_by_event_id` is a SQLite `bank_transactions` tracking column managed by the persistence layer — NOT an emitted property on the `BankTransactionEvent` JSON bus schema, which enforces `additionalProperties: false`.)*

#### Reference Python Implementation
```python
from collections import defaultdict
from datetime import datetime, timezone
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo
import re

STOPWORDS = frozenset({
    "osko", "payid", "payment", "from", "to", "transfer", "direct",
    "credit", "debit", "fast", "received", "deposit", "you", "bank", "alert",
})
TAG_RE = re.compile(r"\bSH-20[0-9]{2}-(?:0[1-9]|1[0-2])-[A-Z]{2,8}(?:-[0-9]{1,6})?\b")
DATE_ONLY_ADAPTERS = frozenset({"csv_import", "pdf_import"})
MAX_INTRADAY_DELTA_SECONDS = 72 * 3600
MAX_EMPTY_PUSH_DELTA_SECONDS = 24 * 3600
AMBIGUITY_EPSILON = 0.05


def _parse_utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp missing timezone offset: {ts!r}")
    return dt.astimezone(timezone.utc)


def _extract_tokens(event: dict) -> set[str]:
    blob = " ".join(
        filter(None, [event.get("counterparty_name"), event.get("description"), event.get("osko_reference")])
    )
    tokens = re.findall(r"[a-z0-9]+", blob.casefold())
    return {t for t in tokens if len(t) >= 2 and t not in STOPWORDS and not t.isdigit()}


def _extract_tags(event: dict) -> set[str]:
    blob = " ".join(filter(None, [event.get("description"), event.get("osko_reference")]))
    return set(TAG_RE.findall(blob.upper()))


def compute_ref_similarity(auth_event: dict, tent_event: dict) -> float:
    if (
        auth_event.get("bpay_biller_code")
        and auth_event.get("bpay_biller_code") == tent_event.get("bpay_biller_code")
        and auth_event.get("bpay_crn")
        and auth_event.get("bpay_crn") == tent_event.get("bpay_crn")
    ):
        return 1.0
    if _extract_tags(auth_event) & _extract_tags(tent_event):
        return 1.0

    tok_a = _extract_tokens(auth_event)
    tok_t = _extract_tokens(tent_event)
    jaccard = (len(tok_a & tok_t) / len(tok_a | tok_t)) if (tok_a and tok_t) else 0.0
    containment = (len(tok_a & tok_t) / len(tok_t)) if tok_t else 0.0

    cp_a = (auth_event.get("counterparty_name") or "").strip().casefold()
    cp_t = (tent_event.get("counterparty_name") or "").strip().casefold()
    seq = SequenceMatcher(None, cp_a, cp_t).ratio() if (cp_a and cp_t) else 0.0

    return min(1.0, max(jaccard, 0.85 * containment, seq))


def match_cross_source_upgrades(
    authoritative_events: list[dict],
    tentative_events: list[dict],
    house_timezone: str = "Australia/Sydney",
) -> tuple[list[tuple[str, str, float]], list[tuple[str, list[str]]]]:
    """
    Global 1-to-1 bipartite matcher upgrading unsuperseded verified_dkim_email /
    tentative_push events into SETTLED authoritative_api / authoritative_file events.
    - Enforces strict +/-72h (259,200s) UTC window for intra-day timestamped sources.
    - Enforces +/-3 local-calendar-day window (converting tentative UTC timestamps into
      house_timezone before .date()) ONLY for date-only csv_import / pdf_import.
    - Enforces symmetric ambiguity detection (epsilon = 0.05) on both A->T and T->A
      before deterministic global greedy 1-to-1 assignment.
    Returns (upgrades[(auth_id, tent_id, score)], ambiguous[(event_id, competing_ids)]).
    """
    house_tz = ZoneInfo(house_timezone)
    settled_auth = [
        a for a in authoritative_events
        if a.get("trust_level") in {"authoritative_api", "authoritative_file"}
        and a.get("status") == "SETTLED"
    ]
    eligible_tent = [
        t for t in tentative_events
        if t.get("trust_level") in {"verified_dkim_email", "tentative_push"}
        and t.get("status", "PENDING_TENTATIVE") in {"PENDING_TENTATIVE", "HELD"}
        and t.get("superseded_by_event_id") is None
    ]

    auth_dt = {a["event_id"]: _parse_utc(a["occurred_at"]) for a in settled_auth}
    tent_dt = {t["event_id"]: _parse_utc(t["occurred_at"]) for t in eligible_tent}

    # Step 1: Collect all eligible candidate edges (a_id, t_id, score, abs_delta_s)
    scored_edges: list[tuple[str, str, float, float]] = []
    empty_push_edges: list[tuple[str, str, float, float]] = []

    for a in settled_auth:
        a_id = a["event_id"]
        a_utc = auth_dt[a_id]
        is_date_only = a.get("source_adapter") in DATE_ONLY_ADAPTERS

        for t in eligible_tent:
            if (
                t["account_id"] != a["account_id"]
                or t["direction"] != a["direction"]
                or t["amount_cents"] != a["amount_cents"]
                or t["currency"] != a["currency"]
            ):
                continue

            t_id = t["event_id"]
            t_utc = tent_dt[t_id]
            abs_delta_s = abs((a_utc - t_utc).total_seconds())
            delta_days = abs((a_utc.date() - t_utc.astimezone(house_tz).date()).days)

            in_window = (delta_days <= 3) if is_date_only else (abs_delta_s <= MAX_INTRADAY_DELTA_SECONDS)
            if not in_window:
                continue

            sim = compute_ref_similarity(a, t)
            threshold = 0.40 if t["trust_level"] == "verified_dkim_email" else 0.25
            if sim >= threshold:
                scored_edges.append((a_id, t_id, sim, abs_delta_s))
            elif t["trust_level"] == "tentative_push" and not _extract_tokens(t):
                in_1d = (delta_days <= 1) if is_date_only else (abs_delta_s <= MAX_EMPTY_PUSH_DELTA_SECONDS)
                if in_1d:
                    empty_push_edges.append((a_id, t_id, 0.0, abs_delta_s))

    # Step 2: Build per-a_id and per-t_id edge lists
    edges_by_a: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
    edges_by_t: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
    for edge in scored_edges:
        edges_by_a[edge[0]].append(edge)
        edges_by_t[edge[1]].append(edge)

    # Step 3: Symmetric ambiguity detection BEFORE greedy assignment
    ambiguous: list[tuple[str, list[str]]] = []
    ambiguous_a: set[str] = set()
    ambiguous_t: set[str] = set()

    for a_id in sorted(edges_by_a):
        cand = sorted(edges_by_a[a_id], key=lambda e: (-e[2], e[3], e[1]))
        if len(cand) >= 2 and (cand[0][2] - cand[1][2]) <= AMBIGUITY_EPSILON:
            best_score = cand[0][2]
            competing_t = sorted(e[1] for e in cand if (best_score - e[2]) <= AMBIGUITY_EPSILON)
            ambiguous_a.add(a_id)
            ambiguous.append((a_id, competing_t))

    for t_id in sorted(edges_by_t):
        cand = sorted(edges_by_t[t_id], key=lambda e: (-e[2], e[3], e[0]))
        if len(cand) >= 2 and (cand[0][2] - cand[1][2]) <= AMBIGUITY_EPSILON:
            best_score = cand[0][2]
            competing_a = sorted(e[0] for e in cand if (best_score - e[2]) <= AMBIGUITY_EPSILON)
            ambiguous_t.add(t_id)
            ambiguous.append((t_id, competing_a))

    # Step 4: Global deterministic greedy 1-to-1 assignment on unambiguous edges
    used_a: set[str] = set()
    used_t: set[str] = set()
    upgrades: list[tuple[str, str, float]] = []

    unambiguous_edges = [
        e for e in scored_edges if e[0] not in ambiguous_a and e[1] not in ambiguous_t
    ]
    unambiguous_edges.sort(key=lambda e: (-e[2], e[3], e[0], e[1]))

    for a_id, t_id, score, _ in unambiguous_edges:
        if a_id in used_a or t_id in used_t:
            continue
        used_a.add(a_id)
        used_t.add(t_id)
        upgrades.append((a_id, t_id, round(score, 4)))

    # Step 5: Safe empty-token tentative_push fallback (strictly 1-to-1 within +/-24h / +/-1d)
    rem_push = [
        e for e in empty_push_edges
        if e[0] not in used_a and e[0] not in ambiguous_a
        and e[1] not in used_t and e[1] not in ambiguous_t
    ]
    push_by_a: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
    push_by_t: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
    for edge in rem_push:
        push_by_a[edge[0]].append(edge)
        push_by_t[edge[1]].append(edge)

    push_ambig_a: set[str] = set()
    push_ambig_t: set[str] = set()
    for a_id in sorted(push_by_a):
        if len(push_by_a[a_id]) > 1:
            push_ambig_a.add(a_id)
            ambiguous.append((a_id, sorted(e[1] for e in push_by_a[a_id])))
    for t_id in sorted(push_by_t):
        if len(push_by_t[t_id]) > 1:
            push_ambig_t.add(t_id)
            ambiguous.append((t_id, sorted(e[0] for e in push_by_t[t_id])))

    auth_by_id = {a["event_id"]: a for a in settled_auth}
    for a_id, t_id, _, _ in sorted(rem_push, key=lambda e: (e[3], e[0], e[1])):
        if a_id in push_ambig_a or t_id in push_ambig_t or a_id in used_a or t_id in used_t:
            continue
        a = auth_by_id[a_id]
        a_utc = auth_dt[a_id]
        is_date_only = a.get("source_adapter") in DATE_ONLY_ADAPTERS
        same_key_auth = [
            other["event_id"] for other in settled_auth
            if other["account_id"] == a["account_id"]
            and other["direction"] == a["direction"]
            and other["amount_cents"] == a["amount_cents"]
            and other["currency"] == a["currency"]
            and (
                abs((auth_dt[other["event_id"]].date() - a_utc.date()).days) <= 1
                if is_date_only
                else abs((auth_dt[other["event_id"]] - a_utc).total_seconds()) <= MAX_EMPTY_PUSH_DELTA_SECONDS
            )
        ]
        if len(same_key_auth) == 1:
            used_a.add(a_id)
            used_t.add(t_id)
            upgrades.append((a_id, t_id, 0.0))
        else:
            ambiguous.append((t_id, sorted(same_key_auth)))

    return upgrades, ambiguous
```

---

### 5.5 NPP / Osko / PayID Reconciliation Engine

#### Structured 280-Char ISO 20022 Memo Grammar & 18-Char BECS Fallback
Australia's New Payments Platform (NPP) / Osko clears 24/7/365 in `< 60 seconds` and supports **280-character ISO 20022** remittance descriptions (compared to ~18 characters on legacy BECS Direct Entry).
- **Canonical Structured Tag (15–16 chars — intentionally fits inside legacy 18-char BECS truncation)**:
  ```regex
  SH-(?P<year>20[0-9]{2})-(?P<month>0[1-9]|1[0-2])-(?P<cat>[A-Z]{2,8})(?:-(?P<bill_id>[0-9]{1,6}))?
  ```
  - Single-bill example: `SH-2026-04-ELEC` or `SH-2026-04-ELEC-42`.
  - Multi-bill 280-char Osko memo: `"SH-2026-04-RENT SH-2026-04-ELEC SH-2026-04-NET"`.
- **Human-Friendly Bracket Alias Grammar**:
  ```regex
  \[(?P<alias>RENT|ELEC|ELECTRICITY|PWR|GAS|WATER|WTR|NET|INTERNET|NBN|RATES|INS|STRM|CONS|GROC|BILLS|ALL)\]
  ```
- **Category Normalization Map**: `RENT → rent`, `ELEC|ELECTRICITY|PWR → electricity`, `GAS → gas`, `WATER|WTR → water`, `NET|INTERNET|NBN → internet`, `RATES|CNCL → council_rates`, `INS → insurance`, `STRM → streaming`, `CONS|GROC → consumables`, `BILLS|ALL → *`.
- **24-Hour Anti-Scam First-Time Hold & 18-Char BECS Fallback**:
  - New housemate PayID transfers often incur a **24-hour anti-scam hold** from Big-4 banks or fall back to legacy BECS (1–2 business days, truncating memos at 18 chars).
  - ShareHouse applies a **±3 Australian business day grace window** (`±5` calendar days across weekends/public holidays) when matching transfers against due dates or resident "Marked Paid" claims.
  - When `len(raw_memo) == 18`, the parser extracts any complete `SH-YYYY-MM-CAT` tag plus any trailing unique category prefix (`SH-YYYY-MM-(?P<cat_prefix>[A-Z]{2,})`) and falls back to resident attribution + subset-sum matching to recover truncated secondary tags.

#### Resident Sender Attribution Hierarchy (Fail-Closed)
1. Exact `payid_hint` match against resident's registered PayID(s).
2. Exact normalized match of `counterparty_name` against `resident.bank_sender_aliases[]` (e.g., `"ALICE SMITH"`, `"A J SMITH"`).
3. High-confidence fuzzy token similarity (`>= 0.95` auto-attribute; `0.85–0.94` routes to HITL for 1-click alias confirmation & persistence).
4. Unknown sender → **remains locked in `PRIVATE_QUARANTINE`** (never guesses a resident).

#### Subset-Sum Lump-Sum Matching & Overpayment Credit Algorithm
Housemates routinely bundle rent + utilities into a single rounded PayID transfer (e.g., owing `$350.00 + $47.82 + $25.00 = $422.82` and transferring `$423.00`).
- **Pi 4 / HA Green Safe Complexity & Zero Silent Truncation**: Pruned Branch-and-Bound DFS with suffix-sum lower/upper bounds over strictly positive charges (`remaining_cents > 0`), bounded by `max_charges = 20` and `max_nodes = 50_000`. If a resident has `> max_charges` (`> 20`) open charges, the engine **NEVER silently slices and auto-settles** (which could hide an equal-sum charge beyond index 19) — it fails closed immediately to `AMBIGUOUS_HITL` for admin review or memo-scoped matching. Executes in `< 1 ms` and `< 1 MB` RAM regardless of dollar magnitude.
- **Credit-Note Pre-Application Rule**: Negative adjustments and solar feed-in credit notes (`4010` / `CREDIT_NOTE`) are pre-applied directly to the resident's `1100:<resident_id>` receivable ledger *before* lump-sum payment matching, so `match_lump_sum()` operates strictly on positive `remaining_cents > 0` charges (failing closed to `UNMATCHED_HITL` if any `remaining_cents <= 0` charge or invalid input is passed).
- **Overpayment Tolerance**: Configurable `max_overpayment_cents` (default `500` = `A$5.00`).
- **Decision Precedence & Memo Contradiction Guard**:
  1. Exact subset-sum (`sum(S) == paid_cents`), filtered by `memo_categories` (even when only `1` candidate subset exists: if a `$25.00 [NET]` transfer only matches `{water: $25.00}`, the empty category intersection refuses auto-settlement and routes to `AMBIGUOUS_HITL`) → unique compatible subset returns `AUTO_MATCH_EXACT` (`overpayment_credit_cents = 0`); `0` compatible or `> 1` subsets returns `AMBIGUOUS_HITL`.
  2. Overpayment-tolerant subset-sum (`paid_cents - max_overpayment_cents <= sum(S) < paid_cents`, evaluated ONLY if 0 exact subsets exist) → unique memo-compatible subset returns `AUTO_MATCH_OVERPAYMENT` with `overpayment_credit_cents = paid_cents - sum(S)` credited to `1100:<resident_id>` (`Resident Receivables`, producing a negative/credit balance per [`docs/06-financial-ledger-and-splitting-engine.md`](./06-financial-ledger-and-splitting-engine.md)); `0` compatible or `> 1` subsets returns `AMBIGUOUS_HITL`.
  3. Unmatched, invalid inputs, or node/charge budget exceeded → `UNMATCHED_HITL` / `AMBIGUOUS_HITL`.

```python
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class OpenCharge:
    charge_id: str
    category: str
    due_date: date
    remaining_cents: int


def match_lump_sum(
    paid_cents: int,
    open_charges: list[OpenCharge],
    memo_categories: set[str] | None = None,
    max_overpayment_cents: int = 500,
    max_charges: int = 20,
    max_nodes: int = 50_000,
) -> dict:
    """
    Pruned Branch-and-Bound subset-sum matcher over strictly positive open charges
    (remaining_cents > 0). Credit notes / negative adjustments MUST be pre-applied
    to the resident's 1100:<resident_id> ledger receivable prior to payment matching;
    any non-positive remaining_cents fails closed to UNMATCHED_HITL.
    If len(open_charges) > max_charges, returns AMBIGUOUS_HITL immediately without
    silently slicing candidates that could mask ambiguity.
    """
    if paid_cents <= 0 or max_overpayment_cents < 0:
        return {"outcome": "UNMATCHED_HITL", "charges": [], "overpayment_credit_cents": 0, "candidates": []}
    if not open_charges or any(c.remaining_cents <= 0 for c in open_charges):
        return {"outcome": "UNMATCHED_HITL", "charges": [], "overpayment_credit_cents": 0, "candidates": []}
    if len(open_charges) > max_charges:
        return {"outcome": "AMBIGUOUS_HITL", "charges": [], "overpayment_credit_cents": 0, "candidates": []}

    memo_categories = {m for m in (memo_categories or set()) if m != "*"}
    ordered = sorted(
        open_charges,
        key=lambda c: (0 if c.category in memo_categories else 1, c.due_date, c.charge_id),
    )
    n = len(ordered)
    suffix = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] + ordered[i].remaining_cents

    exact_solutions: list[list[OpenCharge]] = []
    overpay_solutions: list[list[OpenCharge]] = []
    low_bound = max(1, paid_cents - max_overpayment_cents)
    nodes = 0
    budget_exceeded = False

    def dfs(idx: int, current_sum: int, chosen: list[OpenCharge]) -> None:
        nonlocal nodes, budget_exceeded
        if budget_exceeded:
            return
        nodes += 1
        if nodes > max_nodes:
            budget_exceeded = True
            return
        if current_sum > paid_cents or current_sum + suffix[idx] < low_bound:
            return
        if idx == n:
            if not chosen:
                return
            if current_sum == paid_cents:
                exact_solutions.append(list(chosen))
            elif low_bound <= current_sum < paid_cents:
                overpay_solutions.append(list(chosen))
            return
        chosen.append(ordered[idx])
        dfs(idx + 1, current_sum + ordered[idx].remaining_cents, chosen)
        chosen.pop()
        dfs(idx + 1, current_sum, chosen)

    dfs(0, 0, [])
    if budget_exceeded:
        return {"outcome": "AMBIGUOUS_HITL", "charges": [], "overpayment_credit_cents": 0, "candidates": []}

    def disambiguate(cands: list[list[OpenCharge]]) -> list[list[OpenCharge]]:
        if not memo_categories:
            return cands
        # 1. Prefer subsets covering all tagged memo categories
        full_match = [s for s in cands if memo_categories.issubset({c.category for c in s})]
        if full_match:
            return full_match
        # 2. Enforce non-empty category intersection even when len(cands) == 1;
        #    contradictory memos (e.g. [NET] vs {water}) return [] -> AMBIGUOUS_HITL.
        return [s for s in cands if memo_categories & {c.category for c in s}]

    if exact_solutions:
        cands = disambiguate(exact_solutions)
        if len(cands) == 1:
            return {"outcome": "AUTO_MATCH_EXACT", "charges": cands[0], "overpayment_credit_cents": 0, "candidates": cands}
        return {"outcome": "AMBIGUOUS_HITL", "charges": [], "overpayment_credit_cents": 0, "candidates": cands or exact_solutions}

    if overpay_solutions:
        cands = disambiguate(overpay_solutions)
        if len(cands) == 1:
            matched = cands[0]
            credit = paid_cents - sum(c.remaining_cents for c in matched)
            return {"outcome": "AUTO_MATCH_OVERPAYMENT", "charges": matched, "overpayment_credit_cents": credit, "candidates": cands}
        return {"outcome": "AMBIGUOUS_HITL", "charges": [], "overpayment_credit_cents": 0, "candidates": cands or overpay_solutions}

    return {"outcome": "UNMATCHED_HITL", "charges": [], "overpayment_credit_cents": 0, "candidates": []}
```

#### Worked Numerical Proof & Balanced Double-Entry Posting (Aligned to M3 Canonical CoA)
- **Inputs**: Alice (`res_alice_01`) owes `chg_rent_apr = 35000` (`A$350.00`), `chg_elec_apr = 4782` (`A$47.82`), and `chg_net_apr = 2500` (`A$25.00`); exact sum = `42282` (`A$422.82`). Alice sends `paid_cents = 42300` (`A$423.00`) via Osko/PayID.
- **Output**: `outcome = "AUTO_MATCH_OVERPAYMENT"`, settles all 3 charges, and computes `overpayment_credit_cents = 18` (`A$0.18`).
- **Balanced Immutable `JournalEntry`** (using canonical numeric Chart of Accounts from [`docs/06-financial-ledger-and-splitting-engine.md`](./06-financial-ledger-and-splitting-engine.md)):
  - `Debit  | 1010 House Bank Account — Operating (acct_cba_house_01)` = `42300`
  - `Credit | 1100:res_alice_01 Resident Receivables (chg_rent_apr)` = `35000`
  - `Credit | 1100:res_alice_01 Resident Receivables (chg_elec_apr)` = `4782`
  - `Credit | 1100:res_alice_01 Resident Receivables (chg_net_apr)` = `2500`
  - `Credit | 1100:res_alice_01 Resident Receivables (overpayment credit balance)` = `18`
  - **Double-Entry Invariant**: `SUM(debit_cents) = 42300 == 35000 + 4782 + 2500 + 18 = SUM(credit_cents)` — leaving Alice's `1100:res_alice_01` balance at `-18` cents (`A$0.18` credit carried into the next billing cycle).
- **Ambiguity & Contradiction Safety**: If Bob owes `chg_rent_apr = 35000`, `chg_net_mar = 2500`, and `chg_water_apr = 2500` and transfers `37500` (`A$375.00`) with an empty memo, the engine returns `AMBIGUOUS_HITL` with both subsets (`{rent, net}` and `{rent, water}`). If Bob includes `[NET]` in his memo, `disambiguate()` resolves cleanly to `{rent, net}` → `AUTO_MATCH_EXACT`. Conversely, if a transfer of `2500` (`A$25.00`) tagged `[NET]` is tested against `{water: 2500, internet: 3000}`, `disambiguate()` detects zero intersection between `{"internet"}` and `{"water"}` and routes to `AMBIGUOUS_HITL` rather than silently settling Water.

---

### 5.6 BPAY Auto-Settlement, Non-BPAY Transfers, Arrears & Direct Debit (BECS) / PayTo Matching

1. **Matching Against `ExtractedBill.payment_refs`** ([`specs/bill-extraction.schema.json`](../specs/bill-extraction.schema.json), `PROJECT.md § Interface Contract #2`):
   - **BPAY Outgoing Debit** (`direction == "debit"`, `payment_rail == "bpay"` or non-null `bpay_biller_code` [3–10 numeric digits per AusPayPlus; typically 4–6 digits, e.g., Telstra `755`]):
     - **Fixed CRN (`bpay_crn_type == "fixed"`)**: Match `(bpay_biller_code, bpay_crn)` [CRN 2–20 digits] + payable amount + `occurred_at.date() ∈ [bill.issue_date, bill.due_date + 30d]`.
     - **Variable CRN (`bpay_crn_type == "variable"`, e.g., council rates / strata)**: MUST match the freshly extracted invoice `bpay_crn` (never reuse a cached vendor CRN). If a bank CSV omits `bpay_crn`, auto-match ONLY when a single open bill exists for `(bpay_biller_code, amount_cents)`; otherwise route to 1-click HITL.
     - **Amount Delta**: Matching `(bpay_biller_code, bpay_crn)` with an unexplained `tx.amount_cents != bill.remaining_payable_cents` (partial payment or card/merchant surcharge) NEVER auto-closes the bill; routes to HITL showing the exact cent delta.
   - **Non-BPAY Outgoing Bank Transfers (`bsb`/`account_number` & `payid_type`/`payid_value`)**:
     - For landlord rent, private strata levies, or tradie invoices paid via NPP/Osko/PayID or BECS rather than BPAY, match outgoing debits against `ExtractedBill.payment_refs.{bsb, account_number}` or `ExtractedBill.payment_refs.{payid_type, payid_value}` + `osko_reference` / `counterparty_name` + exact payable amount within `[bill.issue_date, bill.due_date + 14d]`.
   - **PayTo (NPP) & BECS Direct Debit**:
     - **PayTo**: Real-time NPP authorised mandates (e.g., Red Energy live on PayTo via Zepto) → match mandate/vendor alias + exact `amount_cents` within `[bill.due_date - 3d, bill.due_date + 3d]`.
     - **BECS Direct Debit**: AusPayNet has removed the fixed 2030 BECS shutdown date, so BECS and PayTo will coexist for years. BECS clears in 1–3 business days with terse narratives (note: Up Bank surfaced Direct Debit References in-app from **23 March 2026**) → match `vendor.bank_biller_aliases[]` + exact `amount_cents` within `[bill.issue_date, bill.due_date + 5 AU business days]`.
2. **Arrears-Aware Reconciliation (`new_charges_cents`, `previous_balance_cents`, `total_amount_due_cents`)**:
   - Per Contract #2 (`previous_balance_cents - payments_received_cents + new_charges_cents + adjustments_credits_cents == total_amount_due_cents`), M3 splits **ONLY** `new_charges_cents + adjustments_credits_cents` across housemates and **NEVER** re-splits `previous_balance_cents`.
   - When an approved bill carries `previous_balance_cents > 0`:
     - **Case A (`tx.amount_cents == new_charges_cents + adjustments_credits_cents`)**: Prior arrears were paid separately; settle only the current bill's `2010:<vendor_id>` payable.
     - **Case B (`tx.amount_cents == total_amount_due_cents` AND linked prior bill is still `APPROVED` / `PARTIALLY_PAID`)**: One combined vendor payment cleared both prior arrears and new charges → settle both the unpaid prior bill's `2010:<vendor_id>` payable and the current bill's `2010:<vendor_id>` payable in one balanced `JournalEntry` without re-splitting charges.
     - **Case C (`tx.amount_cents == total_amount_due_cents` AND linked prior bill was ALREADY marked `PAID`)**: Potential vendor billing lag or **double-payment risk** (already flagged by `sharehouse_arrears_detected`) → **NEVER auto-settle**; route immediately to Admin HITL displaying `previous_balance_cents`, `payments_received_cents`, and the prior bill's settlement link.
3. **Anti-Double-Counting Invariant & M3 Canonical CoA Postings (Email Bill + Bank Debit = 1 Expense, NOT 2)**:
   - When an outgoing debit matches an approved `Bill` (`APPROVED` / `PARTIALLY_PAID`), ShareHouse records a `ReconciliationLink(link_type="BILL_SETTLEMENT")` and transitions `Bill.status → "PAID"` — **never creating a second expense or re-splitting charges**.
   - **Dedicated House Operating Account Settlement (`1010`)**:
     - `Debit  | 2010:<vendor_id> Vendor Payables` = `amount_cents`
     - `Credit | 1010 House Bank Account — Operating` = `amount_cents`
   - **Autopay Reimbursement to `paid_by` Housemate** (`bill.payment_method ∈ {"autopay", "direct_debit", "payto"}` debited from Bob's personal account):
     - `Debit  | 2010:<vendor_id> Vendor Payables` = `amount_cents`
     - `Credit | 1100:res_bob_02 Resident Receivables (autopay reimbursement credit)` = `amount_cents`
     - Automatically credits Bob's `1100:res_bob_02` operational receivable balance (going negative when the house owes Bob, per [`docs/06-financial-ledger-and-splitting-engine.md`](./06-financial-ledger-and-splitting-engine.md) §2.1) so housemates settle net debts to Bob rather than double-paying the utility.

---

### 5.7 Fail-Closed Mixed-Account Privacy Quarantine, RBAC & HA Custom Events

#### Australian Privacy Act 1988 (Cth) Section 16 & Interpersonal Trust
- The *Privacy Act 1988* (Cth) and Australian Privacy Principles (APPs) bind Australian Government agencies and organisations with annual turnover `> A$3 million` (the small-business exemption remains law as of mid-2026 while Tranche 2 reforms remain proposed).
- **Section 16** explicitly exempts individuals collecting and handling personal information solely for **personal, family, or household affairs**.
- Despite statutory exemption, **interpersonal privacy** is a non-negotiable share-house trust boundary ([`docs/02-user-personas-ux-and-governance.md`](./02-user-personas-ux-and-governance.md)): connecting a head tenant's mixed personal/house bank account MUST NEVER expose salary, medical, dating, or personal retail spending to housemates.

#### Fail-Closed Quarantine & Promotion Rules
1. Every `bank_connections` account defaults to `account_mode = "MIXED_PERSONAL"` (only explicitly dedicated accounts such as an isolated Up Essentials Saver set `account_mode = "DEDICATED_HOUSE"`).
2. **Fail-Closed Default**: Every transaction ingested on a `MIXED_PERSONAL` account (including `verified_dkim_email` alerts, DB-trigger enforced) — and every `unverified_quarantine` or `tentative_push` event on any account — lands with `visibility_scope = "PRIVATE_QUARANTINE"`. Only `DEDICATED_HOUSE` accounts may emit `verified_dkim_email` alerts with `visibility_scope = "SHARED_HOUSE"` (remaining `PENDING_TENTATIVE` until upgraded within `±3 days` or confirmed via reconciliation).
3. **Strict 3-Path Promotion Allowlist & Split-Debit / Rules Automation** (only these paths may transition `visibility_scope` to `"SHARED_HOUSE"`):
   - Authoritative outgoing debit matched to an approved house `Bill` (BPAY Biller Code/CRN, BSB/Account, PayID, or allowlisted house utility vendor), OR
   - Authoritative incoming credit attributed to an active/former `Resident` (verified PayID / allowlisted sender alias / `SH-YYYY-MM-CAT` tag), OR
   - Explicit single-item or **partial split-debit promotion (`bank_transaction_splits`)** by the account owner (`role == "admin"`) in the Quarantine Review UI (writing an immutable `AuditEvent`). Under partial split-debit promotion, a mixed retail transaction (e.g., `$120.00` Bunnings debit containing `$35.00` shared house lightbulbs + `$85.00` personal power tool) promotes ONLY the `$35.00` `SHARED_HOUSE` split while keeping the `$85.00` personal sub-split permanently in `PRIVATE_QUARANTINE`.
   - **Owner-Only Bank Transaction Rules Engine (`bank_transaction_rules`)**: Connection owners can define priority-ordered regex/amount rules (`auto_promote_shared`, `auto_dismiss_private`, `tag_vendor`, `tag_resident`) with a non-mutating `/dry-run` preview; `MIXED_PERSONAL` accounts never expose unmatched transactions regardless of rules.
   - **Account-Downgrade Re-Quarantine Guardrail**: If a connection owner switches an account from `DEDICATED_HOUSE` back to `MIXED_PERSONAL`, `trg_bank_accounts_downgrade_mixed_quarantine` automatically resets unconfirmed `verified_dkim_email` rows back to `PRIVATE_QUARANTINE`.
4. **Virtual House Pool Balance & 30-Day Cashflow Runway Forecast**: On `MIXED_PERSONAL` accounts, `running_balance_cents`, `raw_text`, `source_metadata`, and external `/accounts` balances are strictly stripped from all non-`admin` API responses. Housemates (`member`, `guest`, `former_tenant`) see only the ledger-derived **Virtual House Pool Balance** and the **30-to-90-Day Cashflow Runway Forecast** (`GET /api/v1/banking/cashflow-forecast`, projecting `VirtualHousePoolBalance` + open receivables - approved unpaid bills - `recurring_schedules` + optional `what_if_delta_cents`, driving MQTT `binary_sensor.sharehouse_cashflow_shortfall_risk`):
   $$\text{VirtualHousePoolBalance} = \sum (\text{Confirmed Shared Inflows}) - \sum (\text{Confirmed Shared Outflows})$$
5. **Dual-Listener RBAC & Header Isolation Enforcement** ([`docs/04-security-privacy-and-auth.md`](./04-security-privacy-and-auth.md)):
   - **Ingress Listener (`:8099`)**: Accepts ONLY source IP `172.30.32.2` and resolves identity strictly via `X-Remote-User-Id` (failing closed `401`/`403` if absent).
   - **Opt-In External Listener (`:8098`)**: Defaults to `ports: {"8098/tcp": null}` (disabled in [`specs/config.yaml`](../specs/config.yaml)). Unconditionally strips and ignores ALL `X-Remote-User-*` headers; inbound webhooks authenticate solely via per-connection vaulted HMAC / Standard Webhooks secrets (or vaulted push bearer token), and external portal users authenticate via independent passkey/session/invite credentials.
   - Every non-`admin` SQL query enforces `WHERE visibility_scope = 'SHARED_HOUSE'`.
   - Admin quarantine routes (`GET /api/v1/banking/quarantine`, `POST /api/v1/banking/quarantine/{event_id}/promote`) return `403 Forbidden` to `member`, `guest`, and `former_tenant` roles, and record every admin promotion/dismissal in the append-only `AuditEvent` table.
6. **Personal Budget Exports (`GET /api/v1/exports/personal-budget`)**: Residents can export their own shared expense shares in **Actual Budget** or **Firefly III** CSV/JSON format without exposing housemates' or personal quarantined data.

#### Home Assistant Custom Events (`POST http://supervisor/core/api/events/<event_type>`)

All payload keys conform strictly to [`docs/03-ha-addon-platform-architecture.md`](./03-ha-addon-platform-architecture.md) §5.2 and `PROJECT.md § Interface Contract #5`:

1. **`sharehouse_payment_matched`** *(Emitted on tentative match or HITL match; **NEVER** emitted for `PRIVATE_QUARANTINE` personal transactions)*:
   ```json
   {
     "transaction_event_id": "44444444-4444-4444-8444-444444444401",
     "source_adapter": "email_alert",
     "trust_level": "verified_dkim_email",
     "amount_cents": 11250,
     "currency": "AUD",
     "matched_entity_type": "resident_charge",
     "matched_entity_id": "bill_elec_2026_04",
     "confidence": 0.96,
     "resident_id": "res_bob_02",
     "bill_ids": ["bill_elec_2026_04"],
     "payment_rail": "npp_osko",
     "requires_hitl": false,
     "occurred_at": "2026-04-02T03:20:10Z"
   }
   ```
2. **`sharehouse_payment_confirmed`** *(Emitted ONLY when an authoritative event or admin confirmation posts an immutable `JournalEntry`)*:
   ```json
   {
     "transaction_event_id": "22222222-2222-4222-8222-222222222201",
     "journal_entry_id": "je_20260401_0042",
     "reconciliation_type": "resident_inflow",
     "resident_id": "res_alice_01",
     "bill_id": "bill_rent_2026_04",
     "settled_bill_ids": ["bill_rent_2026_04", "bill_elec_2026_04", "bill_net_2026_04"],
     "settled_charge_ids": ["chg_rent_apr", "chg_elec_apr", "chg_net_apr"],
     "amount_cents": 42300,
     "overpayment_credit_cents": 18,
     "currency": "AUD",
     "confirmed_by_user_id": "system:bank_reconciler",
     "new_balance_cents": -18,
     "payment_rail": "npp_osko",
     "settled_at": "2026-04-01T00:13:02Z"
   }
   ```
3. **`sharehouse_cdr_consent_expiring`** *(Emitted by daily CDR Rule 4.14 watchdog at 30, 14, 7, 1, and 0 days prior to expiry — payload defined in [Section 2.5](#25-cdr-rule-414--12-month-consent-lifecycle--ha-renewal-reminders)).*

---

## 6. Verified Reference Catalog & M4 Traceability Matrix

### 6.1 Complete Verified External Reference Catalog

#### Australian Banks, Fintechs & Aggregator Exclusions (F19 / F21)
- **Up Bank**: https://developer.up.com.au/ · https://github.com/up-banking/api · https://github.com/up-banking/api/blob/master/v1/openapi.json · https://api.up.com.au · https://api.up.com.au/api/v1 · https://up.com.au/tree/ · https://up.com.au/product-terms/ · https://up.com.au/support/FAQ/
- **CommBank (CBA)**: https://www.commbank.com.au/banking/open-banking.html · https://banksync.io/australia/commbank-api · https://pdf2text.ai/en/convert/commonwealth-bank-statement-to-excel/
- **Westpac**: https://www.westpac.com.au/about-westpac/innovation/open-banking/product-api/ · https://subtracker.com.au/blog/download-bank-statement
- **ANZ / ANZ Plus**: https://www.anz.com.au/support/open-banking-data-sharing/ · https://developer.adatree.com.au/docs/connecting-business-accounts/
- **Macquarie, ING, ubank & Mutuals**: https://www.macquarie.com.au/digital-banking/open-banking.html · https://www.ing.com.au/open-banking.html · https://www.ubank.com.au/cdr/apis · https://public.cdr-api.86400.com.au/cds-au/v1/banking/products · https://www.oaic.gov.au/consumer-data-right/consumer-data-right-legislation,-regulation-and-definitions/consumer-data-right-participants
- **Wise, Revolut, PayPal, Business Banks & UK Neobanks**:
  - https://docs.wise.com/guides/developer/auth-and-security/personal-api-token
  - https://www.revolut.com/en-AU/business/business-api/
  - https://developer.revolut.com/docs/api/open-banking
  - https://developer.paypal.com/api/transaction-search/v1
  - https://www.airwallex.com/en-au/blog/zeller-business-transaction-account-review
  - https://hellobooks.ai/compare/thriday
  - https://www.finder.com/uk/current-accounts/starling-vs-monzo
  - https://depositscout.com/news/monzo-adds-six-new-currencies
- **Verified Aggregator Exclusions & International Comparisons**:
  - Plaid: https://support.plaid.com/hc/en-us/articles/27895826947735-What-Plaid-products-are-supported-in-each-country-and-region
  - SimpleFIN: https://beta-bridge.simplefin.org/search-institutions · https://bridge.simplefin.org/
  - GoCardless Bank Account Data (closed July 2025): https://bankaccountdata.gocardless.com/new-signups-disabled · https://www.openbankingtracker.com/blog/best-open-banking-api-providers-developers-2026 · https://actualbudget.org/docs/advanced/bank-sync/gocardless/
  - Akahu (NZ): https://www.akahu.nz/ · https://developers.akahu.nz/docs/personal-apps
  - Enable Banking (EU/UK): https://enablebanking.com/
  - Frollo: https://frollo.com.au/cdr-policy/ · https://billroo.com/compare/billroo-vs-frollo/
  - Tiller: https://banksync.io/comparison/banksync-vs-tiller
  - Buxfer: https://www.buxfer.com/api · https://www.buxfer.com/features/sync/

#### Australian CDR Regulatory Framework & 2026 Personal Bridges (F20)
- **ACCC / OAIC / CDR Official & Legal Analyses**:
  - https://www.accc.gov.au/by-industry/banking-and-finance/the-consumer-data-right
  - https://www.cdr.gov.au/find-a-provider
  - https://www.cdr.gov.au/for-providers/become-accredited-data-recipient
  - https://www.cdr.gov.au/sites/default/files/2024-12/CDR-representatives-fact-sheet-published-20-December-2024.pdf
  - https://www.oaic.gov.au/consumer-data-right/
  - https://www.oaic.gov.au/consumer-data-right/information-for-consumers/what-is-the-consumer-data-right
  - https://www.oaic.gov.au/engage-with-us/submissions/oaic-submission-to-treasurys-cdr-rules-amendments-version-3-consultation
  - https://www.oaic.gov.au/__data/assets/pdf_file/0017/21635/Chapter-B-Key-concepts.pdf
  - https://www.rsm.global/australia/insights/definitive-guide-cdr-access
  - https://www.governanceinstitute.com.au/news_media/the-new-consumer-data-right-and-the-open-banking-regime/
  - https://www.fintechaustralia.org.au/community-news/openfeed-golend-partnership
- **B2B ADRs**:
  - Basiq: https://www.basiq.io/ · https://github.com/we-promise/sure/issues/36
  - Fiskil: https://www.fiskil.com/
  - SISS ACSISS: https://acsiss.com.au/open-banking-in-australia/ · https://acsiss.com.au/consumer-disclosure/
  - Mastercard Open Finance: https://www.mastercard.com/au/en/business/open-finance.html
  - Adatree: https://adatree.com.au/
- **2026 Personal CDR Bridges**:
  - BankSync: https://banksync.io/australia/open-banking-api · https://banksync.io/integrations/webhook · https://banksync.io/alternatives/basiq · https://banksync.io/alternatives/pocketsmith
  - Redbark: https://redbark.com/bank-api · https://redbark.com/docs/compliance/cdr-overview · https://redbark.com/docs/compliance/consent-and-data · https://redbark.com/cdr/data-scopes · https://apps.apple.com/au/app/redbark/id6812982955
  - PocketSmith: https://www.pocketsmith.com/open-banking/australia/ · https://developers.pocketsmith.com/ · https://api.pocketsmith.com/v2/transactions/ · https://learn.pocketsmith.com/feeds/6a6X8SseDD2c7GGGo7tPnc/about-basiq/7y8ba7GQ5vEhqsJUdhTbN5 · https://bilt.me/apps/pocketsmith
  - Lunch Flow: https://www.lunchflow.app/coverage

#### Screen-Scraping Ban, Statement Exports, Alert Emails & Mobile Push (F22)
- **ASIC ePayments Code & Treasury Policy**: https://download.asic.gov.au/media/lloeicwb/epayments-code-published-02-june-2022.pdf · https://www.brightlaw.com.au/asic-report-on-epayments-code-review/ · https://redbark.com/compare/budget-feeder
- **Bank Alert Emails & Anti-Spoofing**: https://skwad.app/bank-alerts/westpac · https://skwad.app/bank-alerts/nab · https://skwad.app/bank-alerts/st-george-bank · https://australiancybersecuritymagazine.com.au/fake-bank-scam-emails-flood-aussie-inboxes/ · https://www.auspayplus.com.au/solutions/payid-faqs
- **Mobile Push Forwarding (Android & iOS 27)**: https://companion.home-assistant.io/docs/core/sensors/ · https://www.reddit.com/r/homeassistant/comments/1x4ydfi/ios_shortcuts_can_read_any_notifications_body_and/ · https://smarthomeassistant.co.uk/articles/home-automation/home-assistant-webhook-guide

#### Australian Payment Rails, Privacy Act & HA Security (F23)
- **NPP / Osko / PayID / BPAY / PayTo**: https://www.auspayplus.com.au/solutions/osko · https://www.auspayplus.com.au/solutions/bpay · https://www.auspayplus.com.au/solutions/npp · https://stripe.com/resources/more/what-is-the-npp · https://www.nab.com.au/content/dam/nabrwd/documents/guides/payment-and-merchants/bpay-user-guide.pdf · https://blog.orbitremit.com/what-is-payto-australia-guide/ · https://qualyhq.com/blog/payto-vs-direct-debit-tuition-payments-australia/
- **Privacy Act 1988 (Cth) & HA Security**: https://www.oaic.gov.au/privacy/privacy-legislation/the-privacy-act · https://www.scalesuite.com.au/resources/privacy-act-changes-for-smes · https://contributors.home-assistant.io/apps/guides/ingress/ · https://contributors.home-assistant.io/apps/guides/security/

### 6.2 M4 Feature Traceability Matrix (F19–F23)

| Feature ID | Requirement Summary | Authoritative Document Section | Machine-Readable Spec / Proof |
|---|---|---|---|
| **F19** | Exhaustive AU Bank/Fintech Matrix (14 rows) + Aggregator & Verified Exclusion Matrix (17 rows) | [Section 1](#1-exhaustive-australian-bank-fintech--aggregator-landscape-f19) | Verified URL catalog (§6.1) |
| **F20** | ACCC/OAIC CDR framework, 6 access models, A\$50k–\$100k/yr ADR barrier, Jan 2026 Scenario 1(b) bridges (BankSync/Redbark/PocketSmith/Lunch Flow), CDR Rule 4.14 12-month renewal | [Section 2](#2-australian-consumer-data-right-cdr--open-banking-deep-dive-f20) | `sharehouse_cdr_consent_expiring` event + `SH_CDR_<CONN_ID>_RENEW` / `SH_CDR_<CONN_ID>_SNOOZE` |
| **F21** | Native Up Bank API v1 connector (PAT in `/data/vault.db`, endpoints, `%2B` encoding, `HELD→SETTLED→DELETED`, HMAC-SHA256 webhooks, LAN polling fallback) + Up Essentials Saver / 2Up PayID setup guide | [Section 3](#3-tier-1-native-up-bank-api-v1-connector--dedicated-house-account-guide-f21) | [`bank-transaction-event.schema.json`](../specs/bank-transaction-event.schema.json) (`up_api` `HELD`/`SETTLED`/`DELETED` examples) |
| **F22** | Hard ban on screen-scraping (ASIC ePayments Code Clause 12.2); universal OFX/QFX/CSV/PDF importer (7 AU presets, MIT `pdfplumber` + MPL-2.0 `pikepdf` + Apache-2.0 `pypdfium2`, excluding AGPL `PyMuPDF`); DKIM-verified Westpac/NAB/St.George emails & PayID anti-spoofing; Android/iOS 27 `tentative_push` (MQTT default + opt-in `:8098` bearer auth) | [Section 4](#4-hard-screen-scraping-prohibition--tier-3-zero-cost-non-api-ingestion-f22) | [`bank-transaction-event.schema.json`](../specs/bank-transaction-event.schema.json) Invariants I1–I3, I5–I8 |
| **F23** | `TransactionSource` ABC, `BankTransactionEvent` bus, running-balance composite hash dedup (all 11 adapters), ±72h / ±3d global bipartite cross-source upgrade, NPP/Osko/PayID 280-char memo + subset-sum lump-sum matching & overpayment credit, BPAY/BSB/PayID/arrears/BECS/PayTo auto-settlement (M3 CoA `1010`/`1100:<id>`/`2010:<id>`), fail-closed Privacy Quarantine & RBAC | [Section 5](#5-pluggable-transactionsource-bus-schema--reconciliation-engine-f23) | [`bank-transaction-event.schema.json`](../specs/bank-transaction-event.schema.json) + verified Python proofs (§5.3, §5.4, §5.5) |
