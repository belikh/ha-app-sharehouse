-- ============================================================================
-- ShareHouse — Canonical SQLite 3 Database Schema (/data/sharehouse.db)
-- ============================================================================
-- Feature: F24 (Canonical SQLite DDL & Data Model Specification)
-- Engine:  SQLite 3.38+ (verified on SQLite 3.45.1)
-- Companion Vault: /data/vault.db is a SEPARATE AES-256-GCM encrypted SQLite
--                  database (chmod 0600, documented in docs/08). Never mix
--                  plaintext secrets or internet-banking passwords/PINs here
--                  (screen-scraping is strictly prohibited under ASIC
--                  ePayments Code Clause 12.2).
-- Monetary Rule:   ALL monetary columns (*_cents) are 64-bit signed INTEGER
--                  minor currency units. ZERO REAL/FLOAT/NUMERIC currency
--                  columns exist anywhere in this schema.
-- Lifecycle:       Canonical fresh-database bootstrap DDL; subsequent schema
--                  upgrades are managed by Alembic migrations (docs/08 §2.7).
-- ============================================================================

PRAGMA foreign_keys = ON;
PRAGMA recursive_triggers = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA wal_autocheckpoint = 1000;
PRAGMA temp_store = MEMORY;

-- ============================================================================
-- DOMAIN 1: HOUSEHOLD SETTINGS, TENANCY, RESIDENTS, PRIVACY & EXTERNAL AUTH
-- ============================================================================

CREATE TABLE house_settings (
    house_id TEXT PRIMARY KEY DEFAULT 'default',
    house_name TEXT NOT NULL CHECK (length(house_name) BETWEEN 1 AND 200),
    property_address TEXT,
    property_postcode TEXT,
    default_currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(default_currency) = 3 AND default_currency GLOB '[A-Z][A-Z][A-Z]'),
    timezone TEXT NOT NULL DEFAULT 'Australia/Sydney',
    vacancy_policy TEXT NOT NULL DEFAULT 'absorb_by_active'
        CHECK (vacancy_policy IN ('absorb_by_active', 'charge_house_fund', 'charge_landlord')),
    total_vacancy_fallback TEXT NOT NULL DEFAULT 'charge_house_fund'
        CHECK (total_vacancy_fallback IN ('charge_house_fund', 'charge_landlord')),
    late_fee_policy TEXT NOT NULL DEFAULT 'shared_equal'
        CHECK (late_fee_policy IN ('shared_equal', 'proportional_to_delinquent_arrears', 'custom_hitl_override')),
    kitty_move_out_policy TEXT NOT NULL DEFAULT 'non_refundable_pool'
        CHECK (kitty_move_out_policy IN ('non_refundable_pool', 'pro_rata_refund')),
    kitty_low_threshold_cents INTEGER NOT NULL DEFAULT 2000
        CHECK (kitty_low_threshold_cents >= 0),
    max_overpayment_cents INTEGER NOT NULL DEFAULT 500
        CHECK (max_overpayment_cents >= 0),
    raw_artifact_retention TEXT NOT NULL DEFAULT '90d'
        CHECK (raw_artifact_retention IN ('0d', '90d', '1y', '7y')),
    former_tenant_grace_days INTEGER NOT NULL DEFAULT 14
        CHECK (former_tenant_grace_days >= 0),
    away_mode_prompt_days INTEGER NOT NULL DEFAULT 3
        CHECK (away_mode_prompt_days >= 1),
    default_split_strategy TEXT NOT NULL DEFAULT 'equal'
        CHECK (default_split_strategy IN (
            'equal', 'room_weight', 'fixed_plus_remainder',
            'percentage_bps', 'hybrid_supply_plus_usage', 'ha_submeter_kwh', 'itemized_lines'
        )),
    settlement_mode TEXT NOT NULL DEFAULT 'house_pool'
        CHECK (settlement_mode IN ('house_pool', 'peer_to_peer')),
    peer_approve_bills_enabled INTEGER NOT NULL DEFAULT 0
        CHECK (peer_approve_bills_enabled IN (0, 1)),
    cloud_llm_enabled INTEGER NOT NULL DEFAULT 0
        CHECK (cloud_llm_enabled IN (0, 1)),
    house_payid_type TEXT
        CHECK (house_payid_type IS NULL OR house_payid_type IN ('email', 'phone', 'abn', 'org_id')),
    house_payid_value TEXT,
    house_bsb TEXT,
    house_account_number TEXT,
    ha_todo_entity_id TEXT,
    ha_calendar_entity_id TEXT,
    bin_schedule_json TEXT NOT NULL DEFAULT '[]',
    wifi_ssid TEXT,
    wifi_security TEXT
        CHECK (wifi_security IS NULL OR wifi_security IN ('WPA', 'WPA2', 'WPA3', 'nopass')),
    wifi_vault_secret_id TEXT,
    landlord_name TEXT,
    landlord_email TEXT,
    landlord_phone TEXT,
    property_manager_agency TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (house_payid_type IS NULL AND house_payid_value IS NULL)
        OR (house_payid_type IS NOT NULL AND house_payid_value IS NOT NULL)
    )
);

CREATE TABLE rooms (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
    weight_milli INTEGER NOT NULL DEFAULT 1000 CHECK (weight_milli > 0),
    base_rent_cents INTEGER CHECK (base_rent_cents IS NULL OR base_rent_cents >= 0),
    ha_submeter_entity_id TEXT,
    notes TEXT,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (house_id, name)
);

CREATE TABLE residents (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    ha_user_id TEXT UNIQUE,
    display_name TEXT NOT NULL CHECK (length(display_name) BETWEEN 1 AND 120),
    full_name TEXT NOT NULL CHECK (length(full_name) BETWEEN 1 AND 200),
    aliases_json TEXT NOT NULL DEFAULT '[]',
    bank_sender_aliases_json TEXT NOT NULL DEFAULT '[]',
    email TEXT,
    phone TEXT,
    payid_type TEXT
        CHECK (payid_type IS NULL OR payid_type IN ('email', 'phone', 'abn', 'org_id')),
    payid_value TEXT,
    role TEXT NOT NULL DEFAULT 'member'
        CHECK (role IN ('admin', 'member', 'guest', 'former_tenant')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    expires_at TEXT
        CHECK (expires_at IS NULL OR length(trim(expires_at, ' ' || char(9, 10, 13))) >= 1),
    ha_is_owner_cached INTEGER NOT NULL DEFAULT 0 CHECK (ha_is_owner_cached IN (0, 1)),
    ha_is_admin_cached INTEGER NOT NULL DEFAULT 0 CHECK (ha_is_admin_cached IN (0, 1)),
    ha_notify_service TEXT,
    email_digest_enabled INTEGER NOT NULL DEFAULT 1 CHECK (email_digest_enabled IN (0, 1)),
    email_digest_attach_pdf INTEGER NOT NULL DEFAULT 1 CHECK (email_digest_attach_pdf IN (0, 1)),
    away_mode_active INTEGER NOT NULL DEFAULT 0 CHECK (away_mode_active IN (0, 1)),
    away_from TEXT,
    away_until TEXT,
    emergency_contact_json TEXT,
    password_hash TEXT,
    calendar_color_hex TEXT
        CHECK (calendar_color_hex IS NULL OR (length(calendar_color_hex) = 7 AND calendar_color_hex GLOB '#[0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f]')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (payid_type IS NULL AND payid_value IS NULL)
        OR (payid_type IS NOT NULL AND payid_value IS NOT NULL)
    ),
    CHECK (away_from IS NULL OR away_until IS NULL OR away_until >= away_from)
);

CREATE INDEX idx_residents_role_active ON residents(house_id, role, is_active);
CREATE UNIQUE INDEX idx_residents_email ON residents(lower(email)) WHERE email IS NOT NULL;

CREATE TRIGGER trg_residents_guest_default_expiry_insert
AFTER INSERT ON residents
WHEN NEW.role = 'guest' AND NEW.expires_at IS NULL
BEGIN
    UPDATE residents
       SET expires_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+14 days')
     WHERE id = NEW.id;
END;

CREATE TRIGGER trg_residents_guest_default_expiry_update
AFTER UPDATE OF role, expires_at ON residents
WHEN NEW.role = 'guest' AND NEW.expires_at IS NULL
BEGIN
    UPDATE residents
       SET expires_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+14 days')
     WHERE id = NEW.id;
END;

CREATE TABLE resident_privacy_settings (
    resident_id TEXT PRIMARY KEY
        REFERENCES residents(id) ON DELETE RESTRICT,
    presence_away_opt_in INTEGER NOT NULL DEFAULT 0 CHECK (presence_away_opt_in IN (0, 1)),
    ha_person_entity_id TEXT,
    presence_status TEXT NOT NULL DEFAULT 'HOME'
        CHECK (presence_status IN ('HOME', 'AWAY')),
    away_since_date TEXT,
    submeter_attribution_opt_in INTEGER NOT NULL DEFAULT 0
        CHECK (submeter_attribution_opt_in IN (0, 1)),
    ha_submeter_entity_ids_json TEXT NOT NULL DEFAULT '[]',
    updated_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resident_power_meters (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default' REFERENCES house_settings(house_id) ON DELETE CASCADE,
    resident_id TEXT NOT NULL REFERENCES residents(id) ON DELETE CASCADE,
    ha_entity_id TEXT NOT NULL,
    device_label TEXT NOT NULL,
    meter_kind TEXT NOT NULL DEFAULT 'energy_kwh'
        CHECK (meter_kind IN ('energy_kwh', 'power_w')),
    unit_of_measurement TEXT,
    attribution_pct_bps INTEGER NOT NULL DEFAULT 10000
        CHECK (attribution_pct_bps BETWEEN 1 AND 10000),
    is_active INTEGER NOT NULL DEFAULT 1
        CHECK (is_active IN (0, 1)),
    created_by_resident_id TEXT REFERENCES residents(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (house_id, resident_id, ha_entity_id)
);
CREATE INDEX IF NOT EXISTS idx_resident_power_meters_house_id ON resident_power_meters(house_id);
CREATE INDEX IF NOT EXISTS idx_resident_power_meters_resident_id ON resident_power_meters(resident_id);
CREATE INDEX IF NOT EXISTS idx_resident_power_meters_entity ON resident_power_meters(house_id, ha_entity_id);

CREATE TABLE occupancies (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    room_id TEXT NOT NULL
        REFERENCES rooms(id) ON DELETE RESTRICT,
    move_in_date TEXT NOT NULL,
    move_out_date TEXT CHECK (move_out_date IS NULL OR move_out_date >= move_in_date),
    bond_amount_cents INTEGER NOT NULL DEFAULT 0 CHECK (bond_amount_cents >= 0),
    bond_custodian TEXT NOT NULL DEFAULT 'statutory_authority'
        CHECK (bond_custodian IN ('statutory_authority', 'landlord_agent', 'head_tenant_sublease')),
    bond_lodgement_ref TEXT,
    prepaid_rent_cents INTEGER NOT NULL DEFAULT 0 CHECK (prepaid_rent_cents >= 0),
    rent_weight_override_milli INTEGER
        CHECK (rent_weight_override_milli IS NULL OR rent_weight_override_milli > 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_occupancies_resident_dates
    ON occupancies(resident_id, move_in_date, move_out_date);
CREATE INDEX idx_occupancies_room_dates
    ON occupancies(room_id, move_in_date, move_out_date);

CREATE TABLE resident_invites (
    id TEXT PRIMARY KEY,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    token_sha256 TEXT NOT NULL UNIQUE
        CHECK (length(token_sha256) = 64 AND token_sha256 NOT GLOB '*[^0-9a-f]*'),
    invite_type TEXT NOT NULL DEFAULT 'onboarding_invite'
        CHECK (invite_type IN ('onboarding_invite', 'magic_link', 'kiosk_token')),
    assigned_role TEXT NOT NULL
        CHECK (assigned_role IN ('admin', 'member', 'guest', 'former_tenant')),
    created_by_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_resident_invites_resident
    ON resident_invites(resident_id, expires_at);

CREATE TABLE external_sessions (
    id TEXT PRIMARY KEY,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    session_token_sha256 TEXT NOT NULL UNIQUE
        CHECK (length(session_token_sha256) = 64 AND session_token_sha256 NOT GLOB '*[^0-9a-f]*'),
    csrf_token_sha256 TEXT NOT NULL
        CHECK (length(csrf_token_sha256) = 64 AND csrf_token_sha256 NOT GLOB '*[^0-9a-f]*'),
    auth_method TEXT NOT NULL
        CHECK (auth_method IN ('passkey', 'argon2id_password', 'magic_link', 'ha_auth_api', 'kiosk')),
    user_agent TEXT,
    client_ip TEXT,
    last_seen_at TEXT NOT NULL,
    idle_expires_at TEXT NOT NULL,
    absolute_expires_at TEXT NOT NULL,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_external_sessions_resident
    ON external_sessions(resident_id, revoked_at);

CREATE TABLE webauthn_credentials (
    id TEXT PRIMARY KEY,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    credential_id_b64url TEXT NOT NULL UNIQUE,
    public_key_cose BLOB NOT NULL,
    sign_count INTEGER NOT NULL DEFAULT 0 CHECK (sign_count >= 0),
    transports_json TEXT NOT NULL DEFAULT '[]',
    device_label TEXT,
    last_used_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_webauthn_credentials_resident
    ON webauthn_credentials(resident_id);

-- ============================================================================
-- DOMAIN 2: EMAIL INGESTION, WATERMARKS, VENDORS & ATTACHMENTS
-- ============================================================================

CREATE TABLE email_accounts (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    label TEXT NOT NULL CHECK (length(label) BETWEEN 1 AND 120),
    channel_type TEXT NOT NULL
        CHECK (channel_type IN (
            'imap_app_password', 'ms_graph_device_code',
            'cloudflare_r2_poll', 'cloudflare_webhook', 'byo_gcp_gmail'
        )),
    email_address TEXT NOT NULL,
    imap_host TEXT,
    imap_port INTEGER DEFAULT 993
        CHECK (imap_port IS NULL OR (imap_port BETWEEN 1 AND 65535)),
    imap_use_tls INTEGER NOT NULL DEFAULT 1 CHECK (imap_use_tls IN (0, 1)),
    imap_read_only_mode INTEGER NOT NULL DEFAULT 1 CHECK (imap_read_only_mode IN (0, 1)),
    imap_idle_enabled INTEGER NOT NULL DEFAULT 0 CHECK (imap_idle_enabled IN (0, 1)),
    poll_interval_minutes INTEGER NOT NULL DEFAULT 5
        CHECK (poll_interval_minutes BETWEEN 2 AND 60),
    trusted_authserv_id TEXT,
    monitored_folders_json TEXT NOT NULL DEFAULT '["INBOX"]',
    vault_secret_id TEXT,
    oauth_refresh_expires_at TEXT,
    gmail_history_id TEXT,
    status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (status IN ('ACTIVE', 'PAUSED', 'AUTH_ERROR', 'TOKEN_EXPIRING', 'DISABLED')),
    last_sync_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE imap_watermarks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email_account_id TEXT NOT NULL
        REFERENCES email_accounts(id) ON DELETE CASCADE,
    mailbox TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL DEFAULT 0 CHECK (uidvalidity >= 0),
    last_uid INTEGER NOT NULL DEFAULT 0 CHECK (last_uid >= 0),
    graph_delta_link TEXT,
    last_synced_at TEXT NOT NULL,
    UNIQUE (email_account_id, mailbox)
);

CREATE TABLE vendor_profiles (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    vendor_slug TEXT NOT NULL CHECK (length(vendor_slug) BETWEEN 1 AND 100),
    vendor_name TEXT NOT NULL CHECK (length(vendor_name) BETWEEN 1 AND 200),
    category TEXT NOT NULL
        CHECK (category IN (
            'electricity', 'gas', 'water', 'internet', 'rent',
            'council_rates', 'insurance', 'streaming', 'consumables', 'other'
        )),
    default_currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(default_currency) = 3 AND default_currency GLOB '[A-Z][A-Z][A-Z]'),
    country_code TEXT NOT NULL DEFAULT 'AU'
        CHECK (length(country_code) = 2 AND country_code GLOB '[A-Z][A-Z]'),
    gst_mode TEXT NOT NULL DEFAULT 'gst_inclusive_10pct'
        CHECK (gst_mode IN ('gst_inclusive_10pct', 'gst_free_0pct', 'vat_other', 'none')),
    default_tax_rate_bps INTEGER NOT NULL DEFAULT 1000
        CHECK (default_tax_rate_bps BETWEEN 0 AND 10000),
    template_id TEXT,
    sender_domains_json TEXT NOT NULL DEFAULT '[]',
    dkim_domains_json TEXT NOT NULL DEFAULT '[]',
    bpay_biller_code TEXT
        CHECK (bpay_biller_code IS NULL OR (length(bpay_biller_code) BETWEEN 3 AND 10 AND bpay_biller_code NOT GLOB '*[^0-9]*')),
    bpay_crn_type TEXT
        CHECK (bpay_crn_type IS NULL OR bpay_crn_type IN ('fixed', 'variable')),
    expected_bpay_crn TEXT
        CHECK (expected_bpay_crn IS NULL OR (length(expected_bpay_crn) BETWEEN 2 AND 20 AND expected_bpay_crn NOT GLOB '*[^0-9]*')),
    bank_biller_aliases_json TEXT NOT NULL DEFAULT '[]',
    expected_nmi TEXT,
    expected_mirn_dpi TEXT,
    expected_account_ref TEXT,
    default_payment_method TEXT NOT NULL DEFAULT 'manual'
        CHECK (default_payment_method IN ('manual', 'autopay', 'direct_debit', 'payto')),
    default_paid_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    default_split_rule_json TEXT NOT NULL DEFAULT '{"strategy":"equal"}',
    auto_approve_enabled INTEGER NOT NULL DEFAULT 0 CHECK (auto_approve_enabled IN (0, 1)),
    auto_approve_threshold REAL NOT NULL DEFAULT 0.95
        CHECK (auto_approve_threshold >= 0.0 AND auto_approve_threshold <= 1.0),
    auto_approve_tiers_json TEXT NOT NULL DEFAULT '["qr_deterministic","template"]',
    prior_approved_bills_count INTEGER NOT NULL DEFAULT 0
        CHECK (prior_approved_bills_count >= 0),
    pdf_password_vault_secret_id TEXT,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (house_id, vendor_slug)
);

CREATE INDEX idx_vendor_profiles_bpay
    ON vendor_profiles(bpay_biller_code) WHERE bpay_biller_code IS NOT NULL;

CREATE TABLE ingested_emails (
    id TEXT PRIMARY KEY,
    email_account_id TEXT
        REFERENCES email_accounts(id) ON DELETE SET NULL,
    mailbox TEXT,
    imap_uidvalidity INTEGER,
    imap_uid INTEGER,
    provider_message_id TEXT,
    message_dedup_hash TEXT NOT NULL
        CHECK (length(message_dedup_hash) = 64 AND message_dedup_hash NOT GLOB '*[^0-9a-f]*'),
    rfc5322_message_id TEXT,
    from_address TEXT,
    from_domain TEXT,
    subject_redacted TEXT,
    received_at TEXT NOT NULL,
    forwarded_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    triage_class TEXT NOT NULL
        CHECK (triage_class IN (
            'UTILITY_BILL', 'BANK_TRANSACTION_ALERT', 'IGNORE_NON_BILL',
            'DUPLICATE_SKIP', 'QUARANTINE_UNKNOWN_SENDER'
        )),
    authserv_id TEXT,
    spf_result TEXT
        CHECK (spf_result IS NULL OR spf_result IN ('pass', 'fail', 'softfail', 'neutral', 'none', 'temperror', 'permerror')),
    dkim_result TEXT
        CHECK (dkim_result IS NULL OR dkim_result IN ('pass', 'fail', 'none', 'temperror', 'permerror')),
    dmarc_result TEXT
        CHECK (dmarc_result IS NULL OR dmarc_result IN ('pass', 'fail', 'none', 'bestguesspass')),
    dkim_domain TEXT,
    body_content_sha256 TEXT
        CHECK (body_content_sha256 IS NULL OR (length(body_content_sha256) = 64 AND body_content_sha256 NOT GLOB '*[^0-9a-f]*')),
    processed_at TEXT NOT NULL
);

CREATE UNIQUE INDEX uq_ingested_emails_account_dedup
    ON ingested_emails(email_account_id, message_dedup_hash)
    WHERE email_account_id IS NOT NULL;
CREATE INDEX idx_ingested_emails_triage
    ON ingested_emails(triage_class, received_at DESC);

CREATE TABLE bill_attachments (
    id TEXT PRIMARY KEY,
    ingested_email_id TEXT
        REFERENCES ingested_emails(id) ON DELETE SET NULL,
    uploaded_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    filename TEXT NOT NULL,
    detected_mime_type TEXT NOT NULL,
    byte_size INTEGER NOT NULL CHECK (byte_size > 0),
    content_sha256 TEXT NOT NULL
        CHECK (length(content_sha256) = 64 AND content_sha256 NOT GLOB '*[^0-9a-f]*'),
    storage_rel_path TEXT,
    is_encrypted_pdf INTEGER NOT NULL DEFAULT 0 CHECK (is_encrypted_pdf IN (0, 1)),
    unlock_status TEXT NOT NULL DEFAULT 'NOT_ENCRYPTED'
        CHECK (unlock_status IN ('NOT_ENCRYPTED', 'UNLOCKED_IN_MEMORY', 'PASSWORD_REQUIRED')),
    retention_expires_at TEXT,
    purged_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_bill_attachments_sha256 ON bill_attachments(content_sha256);
CREATE INDEX idx_bill_attachments_email
    ON bill_attachments(ingested_email_id) WHERE ingested_email_id IS NOT NULL;
CREATE INDEX idx_bill_attachments_retention
    ON bill_attachments(retention_expires_at)
    WHERE purged_at IS NULL AND storage_rel_path IS NOT NULL;

-- ============================================================================
-- DOMAIN 3A: CHART OF ACCOUNTS (28 SEEDED ACCOUNTS), BILLS, SPLITS & CENT DEBT
-- ============================================================================

CREATE TABLE accounts (
    code TEXT PRIMARY KEY
        CHECK (length(code) BETWEEN 1 AND 120 AND length(trim(code, ' ' || char(9, 10, 13))) >= 1),
    name TEXT NOT NULL UNIQUE,
    account_type TEXT NOT NULL
        CHECK (account_type IN ('ASSET', 'LIABILITY', 'EQUITY', 'REVENUE_CREDIT', 'EXPENSE')),
    normal_balance TEXT NOT NULL
        CHECK (normal_balance IN ('DEBIT', 'CREDIT')),
    subledger_scope TEXT NOT NULL
        CHECK (subledger_scope IN ('NONE', 'RESIDENT', 'VENDOR', 'BANK_ACCOUNT')),
    description TEXT NOT NULL,
    is_system INTEGER NOT NULL DEFAULT 1 CHECK (is_system IN (0, 1))
);

INSERT INTO accounts (code, name, account_type, normal_balance, subledger_scope, description) VALUES
-- Assets (1000-1999)
('1010', 'House Bank Account — Operating', 'ASSET', 'DEBIT', 'BANK_ACCOUNT', 'Dedicated house account (e.g., Up Everyday, Up Essentials Saver, 2Up) or virtual House Pool balance on a quarantined mixed account.'),
('1020', 'House Kitty / Petty Cash Fund', 'ASSET', 'DEBIT', 'NONE', 'Physical cash jar or dedicated Up Saver sub-account reserved for shared consumables and kitty-funded vacancy absorption.'),
('1100', 'Resident Receivables', 'ASSET', 'DEBIT', 'RESIDENT', 'Operational running balance per resident (1100:<resident_id>). Positive (> 0) = resident owes house; Negative (< 0) = house owes resident.'),
('1200', 'Landlord / Property Manager Receivable', 'ASSET', 'DEBIT', 'NONE', 'Amounts owed by the landlord (vacant-room share under charge_landlord policy or approved emergency repairs fronted by tenants).'),
('1300', 'Security Bonds Lodged Externally', 'ASSET', 'DEBIT', 'RESIDENT', 'Bond principal held by a statutory bond authority (NSW RBO, VIC RTBA, QLD RTA) or agent trust; offsets 2200.'),
-- Liabilities (2000-2999)
('2010', 'Vendor Payables', 'LIABILITY', 'CREDIT', 'VENDOR', 'Approved unpaid utility/service invoices owed to external vendors (Origin Energy, Sydney Water, Aussie Broadband).'),
('2020', 'Landlord Payable — Rent', 'LIABILITY', 'CREDIT', 'NONE', 'Accrued periodic rent collected/due to landlord or real estate agency.'),
('2200', 'Security Bonds Held (Ring-Fenced)', 'LIABILITY', 'CREDIT', 'RESIDENT', 'Per-resident bond liability (2200:<resident_id>). Strictly ring-fenced from operational 1100 receivables until Move-Out Final Settlement.'),
('2300', 'Prepaid Rent & Advance Deposits', 'LIABILITY', 'CREDIT', 'RESIDENT', 'Rent paid in advance (e.g., 2 weeks upfront at lease start), applied automatically during final tenancy proration.'),
('2400', 'Accrued Unbilled Utilities Holdback', 'LIABILITY', 'CREDIT', 'RESIDENT', 'Optional temporary holdback retained at move-out until actual utility invoices arrive and final true-up completes.'),
-- Equity (3000-3999)
('3010', 'Opening Balance Equity', 'EQUITY', 'CREDIT', 'NONE', 'Used once during onboarding migration (importing initial bank balances, existing IOUs, and lodged bonds).'),
('3020', 'House Kitty Retained Reserve', 'EQUITY', 'CREDIT', 'NONE', 'Unspent equity of the pooled House Kitty (contributions - kitty spend - kitty vacancy absorption). Matches 1020 when fully collected.'),
('3900', 'Settlement & Rounding Clearing', 'EQUITY', 'CREDIT', 'NONE', 'Transient clearing account (net balance MUST return to 0; bounded to +/-1 cent only on external FX/bank-fee conversions; never used for Hamilton splits).'),
-- Revenue & Contra-Expense Credits (4000-4999)
('4010', 'Solar Feed-In & Utility Rebate Credits', 'REVENUE_CREDIT', 'CREDIT', 'VENDOR', 'Net-negative solar feed-in tariff bills, government energy rebates, and vendor refund credit notes.'),
('4900', 'Expense Allocation Recovery (Contra-Expense)', 'REVENUE_CREDIT', 'CREDIT', 'NONE', 'Offsets gross 5xxx expenses when allocated to 1100:<resident_id>, 3020, or 1200. Enforces SUM(5xxx) - (SUM(4010) + SUM(4900)) == 0 when 100% allocated.'),
-- Expenses (5000-5199)
('5010', 'Expense — Electricity', 'EXPENSE', 'DEBIT', 'VENDOR', 'Gross electricity charges (ExtractedBill.category = electricity).'),
('5020', 'Expense — Gas', 'EXPENSE', 'DEBIT', 'VENDOR', 'Gross gas charges (ExtractedBill.category = gas).'),
('5030', 'Expense — Water & Sewerage', 'EXPENSE', 'DEBIT', 'VENDOR', 'Gross water/sewerage charges (ExtractedBill.category = water, typically GST-free in AU).'),
('5040', 'Expense — Internet & Telecom', 'EXPENSE', 'DEBIT', 'VENDOR', 'Gross internet/NBN charges (ExtractedBill.category = internet).'),
('5050', 'Expense — Rent', 'EXPENSE', 'DEBIT', 'NONE', 'Scheduled periodic rent (ExtractedBill.category = rent).'),
('5060', 'Expense — Council Rates & Strata', 'EXPENSE', 'DEBIT', 'VENDOR', 'Council rates/strata (ExtractedBill.category = council_rates, typically GST-free in AU).'),
('5070', 'Expense — Insurance', 'EXPENSE', 'DEBIT', 'VENDOR', 'Shared contents insurance (ExtractedBill.category = insurance).'),
('5080', 'Expense — Streaming & Subscriptions', 'EXPENSE', 'DEBIT', 'VENDOR', 'Shared streaming/subscriptions (ExtractedBill.category = streaming).'),
('5090', 'Expense — Shared Consumables', 'EXPENSE', 'DEBIT', 'NONE', 'Toilet paper, detergent, pantry staples (ExtractedBill.category = consumables).'),
('5100', 'Expense — Maintenance & Repairs', 'EXPENSE', 'DEBIT', 'NONE', 'Shared minor repairs/maintenance.'),
('5110', 'Expense — Vacancy Absorption', 'EXPENSE', 'DEBIT', 'NONE', 'Unoccupied-room utility costs absorbed by House Fund under charge_house_fund; debited ONLY for vacant portion to avoid 5xxx double-counting.'),
('5120', 'Expense — Late Fees & Interest', 'EXPENSE', 'DEBIT', 'VENDOR', 'Overdue penalty/interest charges separated from base consumption so $/kWh metrics stay clean.'),
('5190', 'Expense — Other Shared Costs', 'EXPENSE', 'DEBIT', 'NONE', 'Catch-all shared household costs (ExtractedBill.category = other).');

CREATE TABLE recurring_schedules (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    vendor_id TEXT
        REFERENCES vendor_profiles(id) ON DELETE SET NULL,
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    category TEXT NOT NULL
        CHECK (category IN (
            'electricity', 'gas', 'water', 'internet', 'rent',
            'council_rates', 'insurance', 'streaming', 'consumables', 'other'
        )),
    cadence TEXT NOT NULL
        CHECK (cadence IN ('weekly', 'fortnightly', 'monthly', 'quarterly', 'annual')),
    rrule TEXT NOT NULL,
    next_run_date TEXT NOT NULL,
    last_run_date TEXT,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'),
    split_strategy TEXT NOT NULL DEFAULT 'equal'
        CHECK (split_strategy IN (
            'equal', 'room_weight', 'fixed_plus_remainder',
            'percentage_bps', 'hybrid_supply_plus_usage', 'ha_submeter_kwh', 'itemized_lines'
        )),
    split_rule_json TEXT NOT NULL DEFAULT '{}',
    vacancy_policy TEXT NOT NULL DEFAULT 'absorb_by_active'
        CHECK (vacancy_policy IN ('absorb_by_active', 'charge_house_fund', 'charge_landlord')),
    payment_method TEXT NOT NULL DEFAULT 'manual'
        CHECK (payment_method IN ('manual', 'autopay', 'direct_debit', 'payto')),
    paid_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    auto_post INTEGER NOT NULL DEFAULT 0 CHECK (auto_post IN (0, 1)),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_recurring_schedules_next
    ON recurring_schedules(house_id, is_active, next_run_date);

CREATE TABLE bills (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    vendor_id TEXT
        REFERENCES vendor_profiles(id) ON DELETE RESTRICT,
    ingested_email_id TEXT
        REFERENCES ingested_emails(id) ON DELETE SET NULL,
    primary_attachment_id TEXT
        REFERENCES bill_attachments(id) ON DELETE SET NULL,
    recurring_schedule_id TEXT
        REFERENCES recurring_schedules(id) ON DELETE SET NULL,
    supersedes_bill_id TEXT
        REFERENCES bills(id) ON DELETE RESTRICT
        CHECK (supersedes_bill_id IS NULL OR supersedes_bill_id != id),
    supersedes_invoice_number TEXT,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    vendor_name TEXT NOT NULL CHECK (length(vendor_name) BETWEEN 1 AND 200),
    category TEXT NOT NULL
        CHECK (category IN (
            'electricity', 'gas', 'water', 'internet', 'rent',
            'council_rates', 'insurance', 'streaming', 'consumables', 'other'
        )),
    currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'),
    base_currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(base_currency) = 3 AND base_currency GLOB '[A-Z][A-Z][A-Z]'),
    fx_numerator INTEGER NOT NULL DEFAULT 1 CHECK (fx_numerator > 0),
    fx_denominator INTEGER NOT NULL DEFAULT 1 CHECK (fx_denominator > 0),
    fx_rate_micros INTEGER
        GENERATED ALWAYS AS ((fx_numerator * 1000000) / fx_denominator) STORED,
    fx_source TEXT
        CHECK (fx_source IS NULL OR fx_source IN ('rba_reference', 'card_settlement', 'manual_override', 'same_currency')),
    base_splittable_principal_cents INTEGER,
    fx_fee_cents INTEGER NOT NULL DEFAULT 0 CHECK (fx_fee_cents >= 0),
    issue_date TEXT NOT NULL,
    due_date TEXT,
    period_start TEXT,
    period_end TEXT,
    -- 64-bit signed integer minor currency units (ZERO floats)
    new_charges_cents INTEGER NOT NULL,
    previous_balance_cents INTEGER NOT NULL DEFAULT 0,
    payments_received_cents INTEGER NOT NULL DEFAULT 0
        CHECK (payments_received_cents >= 0),
    adjustments_credits_cents INTEGER NOT NULL DEFAULT 0,
    personal_excluded_cents INTEGER NOT NULL DEFAULT 0
        CHECK (personal_excluded_cents >= 0),
    tax_cents INTEGER NOT NULL DEFAULT 0 CHECK (tax_cents >= 0),
    total_amount_due_cents INTEGER NOT NULL,
    splittable_principal_cents INTEGER
        GENERATED ALWAYS AS (new_charges_cents + adjustments_credits_cents - personal_excluded_cents) STORED,
    tax_rate_bps INTEGER
        CHECK (tax_rate_bps IS NULL OR (tax_rate_bps >= 0 AND tax_rate_bps <= 10000)),
    is_credit_note INTEGER NOT NULL DEFAULT 0 CHECK (is_credit_note IN (0, 1)),
    -- Extraction & lifecycle enums (100% parity with specs/bill-extraction.schema.json)
    meter_read_type TEXT NOT NULL DEFAULT 'not_applicable'
        CHECK (meter_read_type IN ('actual', 'estimated', 'not_applicable')),
    payment_method TEXT NOT NULL DEFAULT 'manual'
        CHECK (payment_method IN ('manual', 'autopay', 'direct_debit', 'payto')),
    paid_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    extraction_tier TEXT NOT NULL
        CHECK (extraction_tier IN ('template', 'qr_deterministic', 'local_llm', 'cloud_llm', 'manual')),
    confidence_score REAL NOT NULL
        CHECK (confidence_score >= 0.0 AND confidence_score <= 1.0),
    validation_status TEXT NOT NULL
        CHECK (validation_status IN ('PASS', 'WARN', 'FAIL')),
    status TEXT NOT NULL DEFAULT 'DRAFT'
        CHECK (status IN (
            'DRAFT', 'NEEDS_REVIEW', 'REJECTED', 'APPROVED', 'PAID_ZERO',
            'DISPUTED', 'VOIDED_AMENDED', 'PARTIALLY_PAID', 'PAID'
        )),
    split_strategy TEXT NOT NULL DEFAULT 'equal'
        CHECK (split_strategy IN (
            'equal', 'room_weight', 'fixed_plus_remainder',
            'percentage_bps', 'hybrid_supply_plus_usage', 'ha_submeter_kwh', 'itemized_lines'
        )),
    vacancy_policy_applied TEXT NOT NULL DEFAULT 'absorb_by_active'
        CHECK (vacancy_policy_applied IN ('absorb_by_active', 'charge_house_fund', 'charge_landlord')),
    -- Payment references (AU BPAY / BSB / PayID / EU IBAN / EPC QR / Swiss QRR)
    bpay_biller_code TEXT
        CHECK (bpay_biller_code IS NULL OR (length(bpay_biller_code) BETWEEN 3 AND 10 AND bpay_biller_code NOT GLOB '*[^0-9]*')),
    bpay_crn TEXT
        CHECK (bpay_crn IS NULL OR (length(bpay_crn) BETWEEN 2 AND 20 AND bpay_crn NOT GLOB '*[^0-9]*')),
    bpay_crn_type TEXT
        CHECK (bpay_crn_type IS NULL OR bpay_crn_type IN ('fixed', 'variable')),
    bsb TEXT,
    account_number TEXT
        CHECK (account_number IS NULL OR (length(account_number) BETWEEN 4 AND 16 AND account_number NOT GLOB '*[^0-9]*')),
    payid_type TEXT
        CHECK (payid_type IS NULL OR payid_type IN ('email', 'phone', 'abn', 'org_id')),
    payid_value TEXT,
    iban TEXT,
    epc_qr_ref TEXT,
    qrr_ref TEXT
        CHECK (qrr_ref IS NULL OR (length(qrr_ref) = 27 AND qrr_ref NOT GLOB '*[^0-9]*')),
    -- Utility supply-point identifiers & physical usage
    nmi TEXT,
    mirn_dpi TEXT,
    account_ref TEXT,
    invoice_number TEXT,
    usage_quantity REAL CHECK (usage_quantity IS NULL OR usage_quantity >= 0.0),
    usage_unit TEXT
        CHECK (usage_unit IS NULL OR usage_unit IN ('kWh', 'MJ', 'kL', 'L', 'GB')),
    -- Provenance & approval metadata
    anomalies_json TEXT NOT NULL DEFAULT '[]',
    field_confidences_json TEXT,
    source_metadata_json TEXT,
    extracted_payload_json TEXT,
    notes TEXT,
    approved_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    approved_at TEXT,
    auto_approved INTEGER NOT NULL DEFAULT 0 CHECK (auto_approved IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Payment reference co-dependencies (mirrors bill-extraction.schema.json allOf)
    CHECK (
        (bpay_crn IS NULL AND bpay_crn_type IS NULL)
        OR (bpay_crn IS NOT NULL AND bpay_crn_type IS NOT NULL AND bpay_biller_code IS NOT NULL)
    ),
    CHECK (
        (payid_type IS NULL AND payid_value IS NULL)
        OR (payid_type IS NOT NULL AND payid_value IS NOT NULL)
    ),
    CHECK (bsb IS NULL OR account_number IS NOT NULL),
    CHECK (
        (usage_quantity IS NULL AND usage_unit IS NULL)
        OR (usage_quantity IS NOT NULL AND usage_unit IS NOT NULL)
    ),
    -- Approval-scoped accounting equation, validation gate & date chronology invariant:
    -- Allows broken DRAFT/NEEDS_REVIEW extractions to enter the HITL queue while
    -- strictly blocking FAIL, unbalanced, or chronologically invalid approved/paid bills.
    CHECK (
        status IN ('DRAFT', 'NEEDS_REVIEW', 'REJECTED', 'VOIDED_AMENDED', 'DISPUTED')
        OR (
            validation_status != 'FAIL'
            AND (previous_balance_cents - payments_received_cents + new_charges_cents + adjustments_credits_cents = total_amount_due_cents)
            AND (due_date IS NULL OR due_date >= issue_date)
            AND (
                (period_start IS NULL AND period_end IS NULL)
                OR (period_start IS NOT NULL AND period_end IS NOT NULL AND period_end >= period_start)
            )
        )
    )
);

CREATE INDEX idx_bills_status_due ON bills(house_id, status, due_date);
CREATE INDEX idx_bills_vendor_period ON bills(vendor_id, period_start, period_end);
CREATE INDEX idx_bills_vendor_invoice
    ON bills(vendor_id, invoice_number) WHERE invoice_number IS NOT NULL;
CREATE INDEX idx_bills_bpay
    ON bills(bpay_biller_code, bpay_crn) WHERE bpay_biller_code IS NOT NULL;
CREATE INDEX idx_bills_ingested_email
    ON bills(ingested_email_id) WHERE ingested_email_id IS NOT NULL;
CREATE INDEX idx_bills_supersedes
    ON bills(supersedes_bill_id) WHERE supersedes_bill_id IS NOT NULL;
CREATE INDEX idx_bills_recurring_schedule
    ON bills(recurring_schedule_id) WHERE recurring_schedule_id IS NOT NULL;

CREATE INDEX idx_bills_primary_attachment
    ON bills(primary_attachment_id);

-- Post-approval immutability triggers on bills (docs/02 §2.2 G5):
-- Once a bill leaves DRAFT/NEEDS_REVIEW, financial/provenance/identity columns are locked,
-- backward/terminal status transitions are forbidden, and REPLACE/DELETE are blocked.
CREATE TRIGGER trg_bills_immutable_update
BEFORE UPDATE ON bills
WHEN OLD.status NOT IN ('DRAFT', 'NEEDS_REVIEW')
 AND (
     NEW.house_id IS NOT OLD.house_id
     OR NEW.vendor_id IS NOT OLD.vendor_id
     OR NEW.ingested_email_id IS NOT OLD.ingested_email_id
     OR NEW.primary_attachment_id IS NOT OLD.primary_attachment_id
     OR NEW.recurring_schedule_id IS NOT OLD.recurring_schedule_id
     OR NEW.supersedes_bill_id IS NOT OLD.supersedes_bill_id
     OR NEW.supersedes_invoice_number IS NOT OLD.supersedes_invoice_number
     OR NEW.vendor_name IS NOT OLD.vendor_name
     OR NEW.category IS NOT OLD.category
     OR NEW.currency IS NOT OLD.currency
     OR NEW.base_currency IS NOT OLD.base_currency
     OR NEW.fx_numerator IS NOT OLD.fx_numerator
     OR NEW.fx_denominator IS NOT OLD.fx_denominator
     OR NEW.fx_source IS NOT OLD.fx_source
     OR NEW.base_splittable_principal_cents IS NOT OLD.base_splittable_principal_cents
     OR NEW.fx_fee_cents IS NOT OLD.fx_fee_cents
     OR NEW.issue_date IS NOT OLD.issue_date
     OR NEW.due_date IS NOT OLD.due_date
     OR NEW.period_start IS NOT OLD.period_start
     OR NEW.period_end IS NOT OLD.period_end
     OR NEW.new_charges_cents IS NOT OLD.new_charges_cents
     OR NEW.previous_balance_cents IS NOT OLD.previous_balance_cents
     OR NEW.payments_received_cents IS NOT OLD.payments_received_cents
     OR NEW.adjustments_credits_cents IS NOT OLD.adjustments_credits_cents
     OR NEW.personal_excluded_cents IS NOT OLD.personal_excluded_cents
     OR NEW.tax_cents IS NOT OLD.tax_cents
     OR NEW.total_amount_due_cents IS NOT OLD.total_amount_due_cents
     OR NEW.tax_rate_bps IS NOT OLD.tax_rate_bps
     OR NEW.is_credit_note IS NOT OLD.is_credit_note
     OR NEW.meter_read_type IS NOT OLD.meter_read_type
     OR NEW.payment_method IS NOT OLD.payment_method
     OR NEW.paid_by_resident_id IS NOT OLD.paid_by_resident_id
     OR NEW.extraction_tier IS NOT OLD.extraction_tier
     OR NEW.confidence_score IS NOT OLD.confidence_score
     OR NEW.validation_status IS NOT OLD.validation_status
     OR NEW.split_strategy IS NOT OLD.split_strategy
     OR NEW.vacancy_policy_applied IS NOT OLD.vacancy_policy_applied
     OR NEW.bpay_biller_code IS NOT OLD.bpay_biller_code
     OR NEW.bpay_crn IS NOT OLD.bpay_crn
     OR NEW.bpay_crn_type IS NOT OLD.bpay_crn_type
     OR NEW.bsb IS NOT OLD.bsb
     OR NEW.account_number IS NOT OLD.account_number
     OR NEW.payid_type IS NOT OLD.payid_type
     OR NEW.payid_value IS NOT OLD.payid_value
     OR NEW.iban IS NOT OLD.iban
     OR NEW.epc_qr_ref IS NOT OLD.epc_qr_ref
     OR NEW.qrr_ref IS NOT OLD.qrr_ref
     OR NEW.nmi IS NOT OLD.nmi
     OR NEW.mirn_dpi IS NOT OLD.mirn_dpi
     OR NEW.account_ref IS NOT OLD.account_ref
     OR NEW.invoice_number IS NOT OLD.invoice_number
     OR NEW.usage_quantity IS NOT OLD.usage_quantity
     OR NEW.usage_unit IS NOT OLD.usage_unit
     OR NEW.anomalies_json IS NOT OLD.anomalies_json
     OR NEW.field_confidences_json IS NOT OLD.field_confidences_json
     OR NEW.source_metadata_json IS NOT OLD.source_metadata_json
     OR NEW.extracted_payload_json IS NOT OLD.extracted_payload_json
     OR NEW.approved_by_resident_id IS NOT OLD.approved_by_resident_id
     OR NEW.approved_at IS NOT OLD.approved_at
     OR NEW.auto_approved IS NOT OLD.auto_approved
     OR (
         NEW.status IS NOT OLD.status
         AND NOT (
             (OLD.status = 'APPROVED' AND NEW.status IN ('PARTIALLY_PAID', 'PAID', 'DISPUTED', 'VOIDED_AMENDED'))
             OR (OLD.status = 'PARTIALLY_PAID' AND NEW.status IN ('PAID', 'DISPUTED', 'VOIDED_AMENDED'))
             OR (OLD.status = 'DISPUTED' AND NEW.status IN ('APPROVED', 'PARTIALLY_PAID', 'PAID', 'VOIDED_AMENDED'))
             OR (OLD.status = 'PAID_ZERO' AND NEW.status = 'VOIDED_AMENDED')
         )
     )
 )
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_POSTED_BILL_EDIT_FORBIDDEN');
END;

CREATE TRIGGER trg_bills_no_replace
BEFORE INSERT ON bills
WHEN EXISTS (SELECT 1 FROM bills WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'BILL_REPLACE_FORBIDDEN');
END;

CREATE TRIGGER trg_bills_immutable_delete
BEFORE DELETE ON bills
WHEN OLD.status NOT IN ('DRAFT', 'NEEDS_REVIEW')
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_POSTED_BILL_DELETE_FORBIDDEN');
END;

CREATE TABLE bill_line_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_id TEXT NOT NULL
        REFERENCES bills(id) ON DELETE CASCADE,
    line_order INTEGER NOT NULL DEFAULT 0,
    description TEXT NOT NULL CHECK (length(description) BETWEEN 1 AND 300),
    charge_type TEXT NOT NULL
        CHECK (charge_type IN (
            'supply_charge', 'usage_charge', 'solar_feed_in',
            'discount', 'rebate', 'fee', 'tax', 'other'
        )),
    quantity REAL CHECK (quantity IS NULL OR quantity >= 0.0),
    unit TEXT,
    amount_cents INTEGER NOT NULL,
    gst_applicable INTEGER CHECK (gst_applicable IS NULL OR gst_applicable IN (0, 1)),
    allocation_mode TEXT NOT NULL DEFAULT 'house_split'
        CHECK (allocation_mode IN ('house_split', 'subset_split', 'personal_excluded')),
    assigned_resident_ids_json TEXT NOT NULL DEFAULT '[]',
    split_rule_json TEXT NOT NULL DEFAULT '{"strategy":"equal"}'
);

CREATE INDEX idx_bill_line_items_bill ON bill_line_items(bill_id, line_order);

CREATE TABLE bill_line_item_allocations (
    id TEXT PRIMARY KEY,
    bill_line_item_id INTEGER NOT NULL
        REFERENCES bill_line_items(id) ON DELETE CASCADE,
    bill_id TEXT NOT NULL
        REFERENCES bills(id) ON DELETE CASCADE,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    share_cents INTEGER NOT NULL,
    tax_share_cents INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_bill_line_item_allocations_item ON bill_line_item_allocations(bill_line_item_id);
CREATE INDEX idx_bill_line_item_allocations_bill ON bill_line_item_allocations(bill_id, resident_id);

CREATE TABLE bill_splits (
    id TEXT PRIMARY KEY,
    bill_id TEXT NOT NULL
        REFERENCES bills(id) ON DELETE RESTRICT,
    target_type TEXT NOT NULL DEFAULT 'RESIDENT'
        CHECK (target_type IN ('RESIDENT', 'HOUSE_FUND', 'LANDLORD')),
    resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    occupied_days INTEGER NOT NULL DEFAULT 0 CHECK (occupied_days >= 0),
    total_period_days INTEGER NOT NULL DEFAULT 0 CHECK (total_period_days >= 0),
    weight_numerator INTEGER NOT NULL DEFAULT 1 CHECK (weight_numerator >= 0),
    weight_denominator INTEGER NOT NULL DEFAULT 1 CHECK (weight_denominator > 0),
    supply_share_cents INTEGER NOT NULL DEFAULT 0,
    usage_share_cents INTEGER NOT NULL DEFAULT 0,
    share_cents INTEGER NOT NULL,
    paid_cents INTEGER NOT NULL DEFAULT 0 CHECK (paid_cents >= 0),
    cent_debt_delta_micro_units INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'PARTIALLY_PAID', 'PAID', 'DISPUTED', 'VOIDED')),
    due_date TEXT,
    settled_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (target_type = 'RESIDENT' AND resident_id IS NOT NULL)
        OR (target_type != 'RESIDENT' AND resident_id IS NULL)
    )
);

CREATE INDEX idx_bill_splits_bill ON bill_splits(bill_id);
CREATE INDEX idx_bill_splits_resident_status
    ON bill_splits(resident_id, status, due_date) WHERE resident_id IS NOT NULL;

CREATE TABLE bill_disputes (
    id TEXT PRIMARY KEY,
    bill_id TEXT NOT NULL
        REFERENCES bills(id) ON DELETE RESTRICT,
    bill_split_id TEXT
        REFERENCES bill_splits(id) ON DELETE RESTRICT,
    opened_by_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    reason TEXT NOT NULL CHECK (length(reason) >= 1),
    status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'DISMISSED', 'RESOLVED_AMENDED')),
    resolution_note TEXT,
    resolved_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    resolved_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_bill_disputes_bill_status ON bill_disputes(bill_id, status);

CREATE TABLE resident_cent_debts (
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'),
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    cent_debt_micro_units INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (house_id, currency, resident_id)
);

-- ============================================================================
-- DOMAIN 4: AUSTRALIAN BANKING & UNIFIED BankTransactionEvent BUS
-- (Created before Domain 3B so journal_entries.bank_tx_event_id and
--  ledger_lines.bank_account_id foreign keys resolve topologically.)
-- ============================================================================

CREATE TABLE bank_connections (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    connection_owner_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    source_adapter TEXT NOT NULL
        CHECK (source_adapter IN (
            'up_api', 'banksync', 'redbark', 'pocketsmith', 'simplefin',
            'ofx_import', 'csv_import', 'pdf_import',
            'email_alert', 'android_notification', 'ios_shortcut'
        )),
    institution_name TEXT NOT NULL,
    label TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (status IN ('ACTIVE', 'PAUSED', 'AUTH_EXPIRED', 'CONSENT_EXPIRED', 'ERROR', 'DISCONNECTED')),
    vault_secret_id TEXT,
    webhook_vault_secret_id TEXT,
    sync_mode TEXT NOT NULL DEFAULT 'POLL'
        CHECK (sync_mode IN ('WEBHOOK', 'POLL', 'FILE_WATCH', 'MANUAL', 'MQTT_PUSH')),
    poll_interval_minutes INTEGER NOT NULL DEFAULT 10
        CHECK (poll_interval_minutes BETWEEN 1 AND 1440),
    sync_cursor_json TEXT,
    last_sync_at TEXT,
    last_webhook_ping_at TEXT,
    -- CDR Rule 4.14 12-month consent lifecycle tracking
    cdr_consent_granted_at TEXT,
    cdr_consent_expires_at TEXT,
    cdr_renewal_url TEXT,
    last_consent_reminder_stage TEXT
        CHECK (last_consent_reminder_stage IS NULL OR last_consent_reminder_stage IN ('30d', '14d', '7d', '1d', 'expired')),
    cdr_compliance_confirmed INTEGER NOT NULL DEFAULT 0
        CHECK (cdr_compliance_confirmed IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_bank_connections_consent_expiry
    ON bank_connections(cdr_consent_expires_at)
    WHERE cdr_consent_expires_at IS NOT NULL;

CREATE TABLE bank_accounts (
    id TEXT PRIMARY KEY,
    bank_connection_id TEXT NOT NULL
        REFERENCES bank_connections(id) ON DELETE RESTRICT,
    owner_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    external_account_id TEXT,
    display_name TEXT NOT NULL,
    account_type TEXT NOT NULL DEFAULT 'TRANSACTIONAL'
        CHECK (account_type IN ('TRANSACTIONAL', 'SAVER', 'ESSENTIALS_SAVER', 'JOINT_2UP', 'CREDIT_CARD', 'OTHER')),
    ownership_type TEXT NOT NULL DEFAULT 'INDIVIDUAL'
        CHECK (ownership_type IN ('INDIVIDUAL', 'JOINT')),
    account_mode TEXT NOT NULL DEFAULT 'MIXED_PERSONAL'
        CHECK (account_mode IN ('MIXED_PERSONAL', 'DEDICATED_HOUSE')),
    is_mixed_account INTEGER
        GENERATED ALWAYS AS (CASE WHEN account_mode = 'MIXED_PERSONAL' THEN 1 ELSE 0 END) STORED,
    currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'),
    bsb TEXT,
    account_number_masked TEXT,
    payid_type TEXT
        CHECK (payid_type IS NULL OR payid_type IN ('email', 'phone', 'abn', 'org_id')),
    payid_value TEXT,
    csv_bank_preset TEXT
        CHECK (csv_bank_preset IS NULL OR csv_bank_preset IN (
            'cba_netbank_csv', 'westpac_csv', 'anz_csv', 'nab_csv',
            'macquarie_csv', 'ing_csv', 'up_csv', 'custom'
        )),
    csv_column_mapping_json TEXT,
    reported_balance_cents INTEGER,
    reported_balance_at TEXT,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (payid_type IS NULL AND payid_value IS NULL)
        OR (payid_type IS NOT NULL AND payid_value IS NOT NULL)
    )
);

CREATE UNIQUE INDEX uq_bank_accounts_conn_ext
    ON bank_accounts(bank_connection_id, external_account_id)
    WHERE external_account_id IS NOT NULL;
CREATE INDEX idx_bank_accounts_connection ON bank_accounts(bank_connection_id);
CREATE INDEX idx_bank_accounts_owner ON bank_accounts(owner_resident_id);

CREATE TABLE bank_transactions (
    event_id TEXT PRIMARY KEY,
    schema_version TEXT NOT NULL DEFAULT '1.0.0',
    external_tx_id TEXT,
    dedup_hash TEXT NOT NULL UNIQUE
        CHECK (length(dedup_hash) = 64 AND dedup_hash NOT GLOB '*[^0-9a-f]*'),
    source_adapter TEXT NOT NULL
        CHECK (source_adapter IN (
            'up_api', 'banksync', 'redbark', 'pocketsmith', 'simplefin',
            'ofx_import', 'csv_import', 'pdf_import',
            'email_alert', 'android_notification', 'ios_shortcut'
        )),
    trust_level TEXT NOT NULL
        CHECK (trust_level IN (
            'authoritative_api', 'authoritative_file',
            'verified_dkim_email', 'tentative_push', 'unverified_quarantine'
        )),
    status TEXT NOT NULL
        CHECK (status IN ('HELD', 'PENDING_TENTATIVE', 'SETTLED', 'DELETED')),
    account_id TEXT NOT NULL
        REFERENCES bank_accounts(id) ON DELETE RESTRICT,
    direction TEXT NOT NULL
        CHECK (direction IN ('credit', 'debit')),
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 1),
    currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'),
    occurred_at TEXT NOT NULL,
    settled_at TEXT,
    running_balance_cents INTEGER,
    counterparty_name TEXT,
    description TEXT NOT NULL,
    payment_rail TEXT NOT NULL
        CHECK (payment_rail IN (
            'npp_osko', 'payid', 'bpay', 'becs_direct_debit',
            'payto', 'card', 'internal', 'unknown'
        )),
    bpay_biller_code TEXT
        CHECK (bpay_biller_code IS NULL OR (length(bpay_biller_code) BETWEEN 3 AND 10 AND bpay_biller_code NOT GLOB '*[^0-9]*')),
    bpay_crn TEXT
        CHECK (bpay_crn IS NULL OR (length(bpay_crn) BETWEEN 2 AND 20 AND bpay_crn NOT GLOB '*[^0-9]*')),
    osko_reference TEXT,
    visibility_scope TEXT NOT NULL DEFAULT 'PRIVATE_QUARANTINE'
        CHECK (visibility_scope IN ('PRIVATE_QUARANTINE', 'SHARED_HOUSE')),
    payid_hint TEXT,
    raw_text TEXT,
    occurrence_index INTEGER NOT NULL DEFAULT 0
        CHECK (occurrence_index >= 0 AND occurrence_index <= 100000),
    -- Email auth telemetry (Invariant I8 for verified_dkim_email)
    email_sender_domain TEXT,
    email_spf TEXT
        CHECK (email_spf IS NULL OR email_spf IN ('pass', 'fail', 'softfail', 'neutral', 'none', 'temperror', 'permerror')),
    email_dkim TEXT
        CHECK (email_dkim IS NULL OR email_dkim IN ('pass', 'fail', 'none', 'temperror', 'permerror')),
    email_dmarc TEXT
        CHECK (email_dmarc IS NULL OR email_dmarc IN ('pass', 'fail', 'none', 'bestguesspass')),
    email_auth_json TEXT,
    -- Cross-source +/-3d upgrade chain
    upgraded_from_event_id TEXT
        REFERENCES bank_transactions(event_id) ON DELETE RESTRICT
        CHECK (upgraded_from_event_id IS NULL OR upgraded_from_event_id != event_id),
    superseded_by_event_id TEXT
        REFERENCES bank_transactions(event_id) ON DELETE RESTRICT
        CHECK (superseded_by_event_id IS NULL OR superseded_by_event_id != event_id),
    source_metadata_json TEXT,
    reconciliation_status TEXT NOT NULL DEFAULT 'UNMATCHED'
        CHECK (reconciliation_status IN (
            'UNMATCHED', 'TENTATIVE_MATCH', 'MATCHED_HITL',
            'CONFIRMED', 'DISMISSED_PRIVATE', 'SUPERSEDED_NOOP'
        )),
    promoted_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    promoted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Invariant I1: unverified_quarantine locked to PRIVATE_QUARANTINE and non-SETTLED
    CHECK (
        trust_level != 'unverified_quarantine'
        OR (visibility_scope = 'PRIVATE_QUARANTINE' AND status IN ('PENDING_TENTATIVE', 'HELD'))
    ),
    -- Invariant I2a: tentative_push cannot self-certify SETTLED/DELETED and MUST remain
    -- strictly PRIVATE_QUARANTINE until upgraded by an authoritative event (schema allOf[1]).
    CHECK (
        trust_level != 'tentative_push'
        OR (status IN ('PENDING_TENTATIVE', 'HELD') AND visibility_scope = 'PRIVATE_QUARANTINE')
    ),
    -- Invariant I2b: verified_dkim_email cannot self-certify SETTLED/DELETED (schema allOf[2]);
    -- MIXED_PERSONAL accounts remain fail-closed PRIVATE_QUARANTINE via triggers below.
    CHECK (
        trust_level != 'verified_dkim_email'
        OR status IN ('PENDING_TENTATIVE', 'HELD')
    ),
    -- Invariant I3: HELD/PENDING_TENTATIVE requires NULL settled_at; SETTLED accepts UTC timestamp or NULL per Contract #3
    CHECK (
        status NOT IN ('HELD', 'PENDING_TENTATIVE')
        OR settled_at IS NULL
    ),
    -- Invariants I4-I7: Strict source_adapter <-> trust_level compatibility
    CHECK (
        (source_adapter IN ('up_api', 'banksync', 'redbark', 'pocketsmith', 'simplefin')
            AND trust_level IN ('authoritative_api', 'unverified_quarantine'))
        OR (source_adapter IN ('ofx_import', 'csv_import', 'pdf_import')
            AND trust_level IN ('authoritative_file', 'unverified_quarantine'))
        OR (source_adapter = 'email_alert'
            AND trust_level IN ('verified_dkim_email', 'unverified_quarantine'))
        OR (source_adapter IN ('android_notification', 'ios_shortcut')
            AND trust_level IN ('tentative_push', 'unverified_quarantine'))
    ),
    -- Invariant I8: Fail-closed all-or-nothing SPF + DKIM + DMARC + non-whitespace sender_domain proof on verified_dkim_email (3VL-safe)
    CHECK (
        trust_level != 'verified_dkim_email'
        OR (
            email_sender_domain IS NULL
            AND email_spf IS NULL
            AND email_dkim IS NULL
            AND email_dmarc IS NULL
        )
        OR (
            email_sender_domain IS NOT NULL
            AND length(trim(email_sender_domain, ' ' || char(9, 10, 13))) >= 1
            AND email_spf IS NOT NULL AND email_spf = 'pass'
            AND email_dkim IS NOT NULL AND email_dkim = 'pass'
            AND email_dmarc IS NOT NULL AND email_dmarc = 'pass'
        )
    )
);

CREATE UNIQUE INDEX uq_bank_tx_adapter_acct_ext
    ON bank_transactions(source_adapter, account_id, external_tx_id)
    WHERE external_tx_id IS NOT NULL;
CREATE INDEX idx_bank_tx_acct_scope_occurred
    ON bank_transactions(account_id, visibility_scope, occurred_at DESC);
CREATE INDEX idx_bank_tx_upgrade_match
    ON bank_transactions(account_id, direction, amount_cents, currency, occurred_at)
    WHERE superseded_by_event_id IS NULL;
CREATE INDEX idx_bank_tx_bpay
    ON bank_transactions(bpay_biller_code, bpay_crn)
    WHERE bpay_biller_code IS NOT NULL;
CREATE INDEX idx_bank_tx_recon_status
    ON bank_transactions(reconciliation_status, visibility_scope);

-- Mixed-Account Privacy Safeguard Triggers: verified_dkim_email on MIXED_PERSONAL
-- (or unlinked) accounts MUST remain fail-closed PRIVATE_QUARANTINE on INSERT and
-- on UPDATE unless backed by a CONFIRMED reconciliation_links confirmation.
CREATE TRIGGER trg_bank_transactions_mixed_dkim_quarantine_insert
BEFORE INSERT ON bank_transactions
WHEN NEW.trust_level = 'verified_dkim_email'
    AND NEW.visibility_scope = 'SHARED_HOUSE'
    AND COALESCE((SELECT account_mode FROM bank_accounts WHERE id = NEW.account_id), 'MIXED_PERSONAL') = 'MIXED_PERSONAL'
BEGIN
    SELECT RAISE(ABORT, 'MIXED_PERSONAL_DKIM_QUARANTINE_REQUIRED');
END;

CREATE TRIGGER trg_bank_transactions_mixed_dkim_quarantine_update
BEFORE UPDATE OF trust_level, visibility_scope, account_id, reconciliation_status ON bank_transactions
WHEN NEW.trust_level = 'verified_dkim_email'
    AND NEW.visibility_scope = 'SHARED_HOUSE'
    AND COALESCE((SELECT account_mode FROM bank_accounts WHERE id = NEW.account_id), 'MIXED_PERSONAL') = 'MIXED_PERSONAL'
    AND NOT (
        NEW.reconciliation_status = 'CONFIRMED'
        AND EXISTS (
            SELECT 1 FROM reconciliation_links rl
            WHERE rl.bank_tx_event_id = NEW.event_id
              AND rl.match_status = 'CONFIRMED'
        )
    )
BEGIN
    SELECT RAISE(ABORT, 'MIXED_PERSONAL_DKIM_QUARANTINE_REQUIRED');
END;

-- Downgrading a bank_account from DEDICATED_HOUSE to MIXED_PERSONAL immediately
-- re-quarantines unconfirmed verified_dkim_email transactions fail-closed.
CREATE TRIGGER trg_bank_accounts_downgrade_mixed_quarantine
AFTER UPDATE OF account_mode ON bank_accounts
WHEN NEW.account_mode = 'MIXED_PERSONAL' AND OLD.account_mode != 'MIXED_PERSONAL'
BEGIN
    UPDATE bank_transactions
       SET visibility_scope = 'PRIVATE_QUARANTINE'
     WHERE account_id = NEW.id
       AND trust_level = 'verified_dkim_email'
       AND visibility_scope = 'SHARED_HOUSE'
       AND NOT (
           reconciliation_status = 'CONFIRMED'
           AND EXISTS (
               SELECT 1 FROM reconciliation_links rl
               WHERE rl.bank_tx_event_id = bank_transactions.event_id
                 AND rl.match_status = 'CONFIRMED'
           )
       );
END;

CREATE TABLE webhook_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_connection_id TEXT NOT NULL
        REFERENCES bank_connections(id) ON DELETE CASCADE,
    provider_event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    received_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    UNIQUE (bank_connection_id, provider_event_id)
);

CREATE INDEX idx_webhook_deliveries_expires ON webhook_deliveries(expires_at);

-- ============================================================================
-- DOMAIN 3B: IMMUTABLE DOUBLE-ENTRY LEDGER, RECONCILIATION & SETTLEMENTS
-- ============================================================================

CREATE TABLE journal_entries (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    entry_number INTEGER NOT NULL CHECK (entry_number >= 1),
    entry_type TEXT NOT NULL
        CHECK (entry_type IN (
            'BILL_POST', 'BILL_REVERSAL', 'CREDIT_NOTE', 'PAYMENT_INFLOW',
            'VENDOR_PAYMENT', 'PEER_SETTLEMENT', 'KITTY_CONTRIBUTION', 'KITTY_SPEND',
            'BOND_LODGE', 'BOND_REFUND', 'HOLDBACK_RESERVE', 'HOLDBACK_TRUEUP',
            'ADJUSTMENT', 'OPENING_BALANCE'
        )),
    is_posted INTEGER NOT NULL DEFAULT 0 CHECK (is_posted IN (0, 1)),
    reverses_entry_id TEXT
        REFERENCES journal_entries(id) ON DELETE RESTRICT
        CHECK (reverses_entry_id IS NULL OR reverses_entry_id != id),
    bill_id TEXT
        REFERENCES bills(id) ON DELETE RESTRICT,
    bank_tx_event_id TEXT
        REFERENCES bank_transactions(event_id) ON DELETE RESTRICT,
    idempotency_key TEXT NOT NULL UNIQUE,
    currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'),
    base_currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(base_currency) = 3 AND base_currency GLOB '[A-Z][A-Z][A-Z]'),
    fx_numerator INTEGER NOT NULL DEFAULT 1 CHECK (fx_numerator > 0),
    fx_denominator INTEGER NOT NULL DEFAULT 1 CHECK (fx_denominator > 0),
    effective_date TEXT NOT NULL,
    posted_at_utc TEXT NOT NULL,
    created_by_ha_user_id TEXT NOT NULL,
    memo TEXT NOT NULL DEFAULT '',
    UNIQUE (house_id, entry_number),
    CHECK (entry_type != 'BILL_REVERSAL' OR reverses_entry_id IS NOT NULL)
);

CREATE UNIQUE INDEX uq_journal_entries_reverses_entry_id
    ON journal_entries(reverses_entry_id)
    WHERE reverses_entry_id IS NOT NULL;
CREATE INDEX idx_journal_entries_bill
    ON journal_entries(bill_id) WHERE bill_id IS NOT NULL;
CREATE INDEX idx_journal_entries_bank_tx
    ON journal_entries(bank_tx_event_id) WHERE bank_tx_event_id IS NOT NULL;
CREATE INDEX idx_journal_entries_date
    ON journal_entries(house_id, effective_date DESC);

CREATE TABLE ledger_lines (
    id TEXT PRIMARY KEY,
    journal_entry_id TEXT NOT NULL
        REFERENCES journal_entries(id) ON DELETE RESTRICT,
    account_code TEXT NOT NULL
        REFERENCES accounts(code) ON DELETE RESTRICT,
    resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    vendor_id TEXT
        REFERENCES vendor_profiles(id) ON DELETE RESTRICT,
    bank_account_id TEXT
        REFERENCES bank_accounts(id) ON DELETE RESTRICT,
    debit_cents INTEGER NOT NULL DEFAULT 0 CHECK (debit_cents >= 0),
    credit_cents INTEGER NOT NULL DEFAULT 0 CHECK (credit_cents >= 0),
    cent_debt_delta_micro_units INTEGER NOT NULL DEFAULT 0,
    memo TEXT,
    CHECK ((debit_cents > 0 AND credit_cents = 0) OR (credit_cents > 0 AND debit_cents = 0))
);

CREATE INDEX idx_ledger_lines_entry ON ledger_lines(journal_entry_id);
CREATE INDEX idx_ledger_lines_acct_resident
    ON ledger_lines(account_code, resident_id) WHERE resident_id IS NOT NULL;
CREATE INDEX idx_ledger_lines_acct_vendor
    ON ledger_lines(account_code, vendor_id) WHERE vendor_id IS NOT NULL;
CREATE INDEX idx_ledger_lines_acct_bank
    ON ledger_lines(account_code, bank_account_id) WHERE bank_account_id IS NOT NULL;

-- ----------------------------------------------------------------------------
-- Double-Entry Ledger Triggers (All 8 Verbatim from docs/06 §2.2 + 9th Pre-Seal
-- UPDATE OF reverses_entry_id Guard + 2 BEFORE INSERT Anti-Replace Guards)
-- ----------------------------------------------------------------------------

-- 0a. Prevent bypassing seal validation via direct INSERT with is_posted != 0
CREATE TRIGGER trg_journal_entries_must_start_unsealed
BEFORE INSERT ON journal_entries
WHEN NEW.is_posted != 0
BEGIN
    SELECT RAISE(ABORT, 'JOURNAL_ENTRY_MUST_START_UNSEALED');
END;

-- 0b. Prevent reversing an unsealed (draft/in-flight) journal entry on INSERT
CREATE TRIGGER trg_journal_entries_reverse_only_sealed
BEFORE INSERT ON journal_entries
WHEN NEW.reverses_entry_id IS NOT NULL
 AND COALESCE((SELECT is_posted FROM journal_entries WHERE id = NEW.reverses_entry_id), 0) != 1
BEGIN
    SELECT RAISE(ABORT, 'CANNOT_REVERSE_UNSEALED_ENTRY');
END;

-- 0c. Defense-in-depth: Prevent setting reverses_entry_id to an unsealed entry via pre-seal UPDATE
CREATE TRIGGER trg_journal_entries_update_reverse_only_sealed
BEFORE UPDATE OF reverses_entry_id ON journal_entries
WHEN NEW.reverses_entry_id IS NOT NULL
 AND COALESCE((SELECT is_posted FROM journal_entries WHERE id = NEW.reverses_entry_id), 0) != 1
BEGIN
    SELECT RAISE(ABORT, 'CANNOT_REVERSE_UNSEALED_ENTRY');
END;

-- 1. Enforce SUM(debit_cents) == SUM(credit_cents) and >= 2 lines on seal transition
CREATE TRIGGER trg_journal_entries_seal_balance
BEFORE UPDATE OF is_posted ON journal_entries
WHEN NEW.is_posted = 1 AND OLD.is_posted = 0
BEGIN
    SELECT RAISE(ABORT, 'UNBALANCED_JOURNAL_ENTRY')
    WHERE (SELECT COALESCE(SUM(debit_cents), 0) - COALESCE(SUM(credit_cents), 0)
           FROM ledger_lines WHERE journal_entry_id = NEW.id) != 0
       OR (SELECT COUNT(*) FROM ledger_lines WHERE journal_entry_id = NEW.id) < 2;
END;

-- 2. Enforce strict post-seal immutability on journal_entries and ledger_lines
CREATE TRIGGER trg_journal_entries_immutable_update
BEFORE UPDATE ON journal_entries
WHEN OLD.is_posted = 1
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_JOURNAL_ENTRY');
END;

CREATE TRIGGER trg_journal_entries_immutable_delete
BEFORE DELETE ON journal_entries
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_JOURNAL_ENTRY');
END;

CREATE TRIGGER trg_ledger_lines_no_insert_after_seal
BEFORE INSERT ON ledger_lines
WHEN (SELECT is_posted FROM journal_entries WHERE id = NEW.journal_entry_id) = 1
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_JOURNAL_ENTRY');
END;

CREATE TRIGGER trg_ledger_lines_immutable_update
BEFORE UPDATE ON ledger_lines
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_LEDGER_LINE');
END;

CREATE TRIGGER trg_ledger_lines_immutable_delete
BEFORE DELETE ON ledger_lines
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_LEDGER_LINE');
END;

-- 3. Defense-in-depth BEFORE INSERT anti-REPLACE guards (block INSERT OR REPLACE /
--    REPLACE INTO even if an external SQLite connection omits PRAGMA recursive_triggers = ON)
CREATE TRIGGER trg_journal_entries_no_replace
BEFORE INSERT ON journal_entries
WHEN EXISTS (
    SELECT 1 FROM journal_entries
    WHERE id = NEW.id
       OR idempotency_key = NEW.idempotency_key
       OR (house_id = NEW.house_id AND entry_number = NEW.entry_number)
       OR (NEW.reverses_entry_id IS NOT NULL AND reverses_entry_id = NEW.reverses_entry_id)
)
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_JOURNAL_ENTRY');
END;

CREATE TRIGGER trg_ledger_lines_no_replace
BEFORE INSERT ON ledger_lines
WHEN EXISTS (SELECT 1 FROM ledger_lines WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE_LEDGER_LINE');
END;

CREATE TABLE reconciliation_links (
    id TEXT PRIMARY KEY,
    bank_tx_event_id TEXT NOT NULL
        REFERENCES bank_transactions(event_id) ON DELETE RESTRICT,
    link_type TEXT NOT NULL
        CHECK (link_type IN (
            'BILL_SETTLEMENT', 'AUTOPAY_REIMBURSEMENT', 'RESIDENT_INFLOW',
            'LUMP_SUM_SPLIT', 'OVERPAYMENT_CREDIT', 'MOVE_OUT_SETTLEMENT',
            'KITTY_CONTRIBUTION'
        )),
    bill_id TEXT
        REFERENCES bills(id) ON DELETE RESTRICT,
    bill_split_id TEXT
        REFERENCES bill_splits(id) ON DELETE RESTRICT,
    resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    journal_entry_id TEXT
        REFERENCES journal_entries(id) ON DELETE RESTRICT,
    matched_amount_cents INTEGER NOT NULL CHECK (matched_amount_cents > 0),
    settled_base_amount_cents INTEGER
        CHECK (settled_base_amount_cents IS NULL OR settled_base_amount_cents > 0),
    fx_clearing_delta_cents INTEGER NOT NULL DEFAULT 0,
    match_confidence REAL NOT NULL DEFAULT 1.0
        CHECK (match_confidence >= 0.0 AND match_confidence <= 1.0),
    match_status TEXT NOT NULL DEFAULT 'PROPOSED_HITL'
        CHECK (match_status IN ('PROPOSED_HITL', 'AUTO_MATCHED', 'CONFIRMED', 'REJECTED', 'REVERSED')),
    match_reason TEXT,
    confirmed_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    confirmed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_recon_links_bank_tx ON reconciliation_links(bank_tx_event_id);
CREATE INDEX idx_recon_links_bill
    ON reconciliation_links(bill_id) WHERE bill_id IS NOT NULL;
CREATE INDEX idx_recon_links_split
    ON reconciliation_links(bill_split_id) WHERE bill_split_id IS NOT NULL;
CREATE INDEX idx_recon_links_status ON reconciliation_links(match_status);

-- Re-quarantine MIXED_PERSONAL verified_dkim_email rows if their backing
-- CONFIRMED reconciliation_link is reversed, rejected, moved, or deleted.
CREATE TRIGGER trg_reconciliation_links_quarantine_on_update
AFTER UPDATE OF match_status, bank_tx_event_id ON reconciliation_links
WHEN (OLD.match_status = 'CONFIRMED' AND NEW.match_status != 'CONFIRMED')
  OR (OLD.match_status = 'CONFIRMED' AND NEW.bank_tx_event_id != OLD.bank_tx_event_id)
BEGIN
    UPDATE bank_transactions
       SET visibility_scope = 'PRIVATE_QUARANTINE',
           reconciliation_status = 'UNMATCHED'
     WHERE event_id = OLD.bank_tx_event_id
       AND trust_level = 'verified_dkim_email'
       AND visibility_scope = 'SHARED_HOUSE'
       AND COALESCE((SELECT account_mode FROM bank_accounts WHERE id = bank_transactions.account_id), 'MIXED_PERSONAL') = 'MIXED_PERSONAL'
       AND NOT EXISTS (
           SELECT 1 FROM reconciliation_links rl
           WHERE rl.bank_tx_event_id = OLD.bank_tx_event_id
             AND rl.match_status = 'CONFIRMED'
       );
END;

CREATE TRIGGER trg_reconciliation_links_quarantine_on_delete
AFTER DELETE ON reconciliation_links
WHEN OLD.match_status = 'CONFIRMED'
BEGIN
    UPDATE bank_transactions
       SET visibility_scope = 'PRIVATE_QUARANTINE',
           reconciliation_status = 'UNMATCHED'
     WHERE event_id = OLD.bank_tx_event_id
       AND trust_level = 'verified_dkim_email'
       AND visibility_scope = 'SHARED_HOUSE'
       AND COALESCE((SELECT account_mode FROM bank_accounts WHERE id = bank_transactions.account_id), 'MIXED_PERSONAL') = 'MIXED_PERSONAL'
       AND NOT EXISTS (
           SELECT 1 FROM reconciliation_links rl
           WHERE rl.bank_tx_event_id = OLD.bank_tx_event_id
             AND rl.match_status = 'CONFIRMED'
       );
END;

CREATE TABLE payment_claims (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    payment_type TEXT NOT NULL
        CHECK (payment_type IN ('resident_inflow', 'vendor_payment', 'peer_settlement')),
    status TEXT NOT NULL DEFAULT 'PENDING_CONFIRMATION'
        CHECK (status IN ('PENDING_CONFIRMATION', 'CONFIRMED', 'REJECTED')),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'),
    resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    counterparty_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    bill_ids_json TEXT NOT NULL DEFAULT '[]',
    osko_reference TEXT,
    effective_date TEXT NOT NULL,
    proof_attachment_id TEXT
        REFERENCES bill_attachments(id) ON DELETE SET NULL,
    journal_entry_id TEXT
        REFERENCES journal_entries(id) ON DELETE RESTRICT,
    created_by_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    confirmed_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    confirmed_at TEXT,
    rejection_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        payment_type != 'peer_settlement'
        OR (resident_id IS NOT NULL AND counterparty_resident_id IS NOT NULL AND resident_id != counterparty_resident_id)
    ),
    CHECK (
        status != 'CONFIRMED'
        OR (confirmed_by_resident_id IS NOT NULL AND confirmed_at IS NOT NULL)
    )
);

CREATE INDEX idx_payment_claims_house_status ON payment_claims(house_id, status, effective_date DESC);
CREATE INDEX idx_payment_claims_resident
    ON payment_claims(resident_id, status) WHERE resident_id IS NOT NULL;
CREATE INDEX idx_payment_claims_proof_attachment
    ON payment_claims(proof_attachment_id);

CREATE TABLE move_out_settlements (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    occupancy_id TEXT NOT NULL
        REFERENCES occupancies(id) ON DELETE RESTRICT,
    move_out_date TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'),
    settlement_mode TEXT NOT NULL DEFAULT 'final_clean_break'
        CHECK (settlement_mode IN ('final_clean_break', 'holdback_and_trueup')),
    bond_custodian TEXT NOT NULL DEFAULT 'statutory_authority'
        CHECK (bond_custodian IN ('statutory_authority', 'landlord_agent', 'head_tenant_sublease')),
    open_receivable_cents INTEGER NOT NULL DEFAULT 0,
    prorated_final_rent_cents INTEGER NOT NULL DEFAULT 0,
    prepaid_rent_refund_cents INTEGER NOT NULL DEFAULT 0
        CHECK (prepaid_rent_refund_cents >= 0),
    accrued_utility_cents INTEGER NOT NULL DEFAULT 0
        CHECK (accrued_utility_cents >= 0),
    holdback_buffer_cents INTEGER NOT NULL DEFAULT 0
        CHECK (holdback_buffer_cents >= 0),
    kitty_refund_cents INTEGER NOT NULL DEFAULT 0
        CHECK (kitty_refund_cents >= 0),
    bond_held_cents INTEGER NOT NULL DEFAULT 0
        CHECK (bond_held_cents >= 0),
    bond_deductions_cents INTEGER NOT NULL DEFAULT 0
        CHECK (bond_deductions_cents >= 0),
    cash_bond_refund_cents INTEGER NOT NULL DEFAULT 0
        CHECK (cash_bond_refund_cents >= 0),
    net_cash_to_resident_cents INTEGER NOT NULL,
    osko_settlement_memo TEXT,
    pdf_storage_rel_path TEXT,
    pdf_sha256 TEXT
        CHECK (pdf_sha256 IS NULL OR (length(pdf_sha256) = 64 AND pdf_sha256 NOT GLOB '*[^0-9a-f]*')),
    offboarding_checklist_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'DRAFT'
        CHECK (status IN ('DRAFT', 'PENDING_CONFIRMATION', 'HOLDING_UTILITY_TRUEUP', 'SETTLED', 'CANCELLED')),
    journal_entry_id TEXT
        REFERENCES journal_entries(id) ON DELETE RESTRICT,
    confirmed_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    settled_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Australian statutory bond authority guardrail: head tenant never pays out
    -- RBO / RTBA / RTA lodged bond directly in cash
    CHECK (bond_custodian != 'statutory_authority' OR cash_bond_refund_cents = 0)
);

CREATE INDEX idx_move_out_settlements_resident
    ON move_out_settlements(resident_id, status);

-- ============================================================================
-- DOMAIN 5: HOUSEHOLD OPERATIONS, CHORES, CONSUMABLES, MAINTENANCE & GOVERNANCE
-- ============================================================================

CREATE TABLE chores (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 160),
    description TEXT,
    assignment_mode TEXT NOT NULL DEFAULT 'round_robin'
        CHECK (assignment_mode IN ('round_robin', 'effort_normalized_least_done', 'claimable_pool')),
    effort_points INTEGER NOT NULL DEFAULT 2 CHECK (effort_points BETWEEN 1 AND 5),
    recurrence_rrule TEXT,
    schedule_type TEXT NOT NULL DEFAULT 'fixed_rrule'
        CHECK (schedule_type IN ('fixed_rrule', 'after_completion', 'ha_state_trigger')),
    after_completion_days INTEGER
        CHECK (after_completion_days IS NULL OR after_completion_days >= 1),
    ha_trigger_entity_id TEXT,
    ha_trigger_state TEXT,
    grace_hours INTEGER NOT NULL DEFAULT 24 CHECK (grace_hours >= 0),
    nfc_tag_id TEXT UNIQUE,
    excluded_resident_ids_json TEXT NOT NULL DEFAULT '[]',
    rotation_order_json TEXT NOT NULL DEFAULT '[]',
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        (schedule_type != 'after_completion' OR after_completion_days IS NOT NULL)
        AND (schedule_type != 'ha_state_trigger' OR ha_trigger_entity_id IS NOT NULL)
    )
);

CREATE TABLE chore_assignments (
    id TEXT PRIMARY KEY,
    chore_id TEXT NOT NULL
        REFERENCES chores(id) ON DELETE CASCADE,
    assigned_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    due_at TEXT NOT NULL,
    snoozed_until TEXT,
    effort_points_snapshot INTEGER NOT NULL CHECK (effort_points_snapshot BETWEEN 1 AND 5),
    status TEXT NOT NULL DEFAULT 'SCHEDULED'
        CHECK (status IN (
            'SCHEDULED', 'SKIPPED_AWAY', 'DUE', 'SNOOZED',
            'SWAP_REQUESTED', 'SWAPPED', 'OVERDUE_GENTLE', 'COMPLETED'
        )),
    completed_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    completed_via TEXT
        CHECK (completed_via IS NULL OR completed_via IN (
            'ingress_ui', 'external_portal', 'kiosk',
            'actionable_notification', 'nfc_tag', 'assist'
        )),
    completed_at TEXT,
    calendar_event_uid TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_chore_assignments_chore
    ON chore_assignments(chore_id);
CREATE INDEX idx_chore_assignments_resident_status
    ON chore_assignments(assigned_resident_id, status, due_at);
CREATE INDEX idx_chore_assignments_due
    ON chore_assignments(status, due_at);

CREATE TABLE chore_swaps (
    id TEXT PRIMARY KEY,
    chore_assignment_id TEXT NOT NULL
        REFERENCES chore_assignments(id) ON DELETE CASCADE,
    requester_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    target_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    accepted_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    compensated_assignment_id TEXT
        REFERENCES chore_assignments(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'ACCEPTED', 'DECLINED', 'EXPIRED', 'CANCELLED')),
    note TEXT,
    expires_at TEXT,
    resolved_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_chore_swaps_assignment ON chore_swaps(chore_assignment_id);

CREATE TABLE chore_acknowledgements (
    id TEXT PRIMARY KEY,
    chore_assignment_id TEXT NOT NULL
        REFERENCES chore_assignments(id) ON DELETE CASCADE,
    from_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    emoji TEXT NOT NULL DEFAULT '🙏',
    note TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (chore_assignment_id, from_resident_id)
);

CREATE INDEX idx_chore_acks_assignment ON chore_acknowledgements(chore_assignment_id);

CREATE TABLE consumables (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 160),
    category TEXT,
    quantity REAL CHECK (quantity IS NULL OR quantity >= 0.0),
    unit TEXT,
    brand_note TEXT,
    urgency TEXT NOT NULL DEFAULT 'normal'
        CHECK (urgency IN ('low', 'normal', 'urgent')),
    preferred_store TEXT,
    stock_qty REAL CHECK (stock_qty IS NULL OR stock_qty >= 0.0),
    min_stock_qty REAL CHECK (min_stock_qty IS NULL OR min_stock_qty >= 0.0),
    par_level_qty REAL CHECK (par_level_qty IS NULL OR par_level_qty >= 0.0),
    barcode_ean TEXT,
    best_before_date TEXT,
    cost_mode TEXT NOT NULL DEFAULT 'bought_it_auto_split'
        CHECK (cost_mode IN ('bought_it_auto_split', 'who_bought_last')),
    funding_source TEXT NOT NULL DEFAULT 'equal_split'
        CHECK (funding_source IN ('equal_split', 'house_kitty')),
    status TEXT NOT NULL DEFAULT 'NEEDED'
        CHECK (status IN ('NEEDED', 'IN_STOCK', 'ARCHIVED')),
    ha_todo_item_uid TEXT,
    nfc_tag_id TEXT UNIQUE,
    last_bought_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    next_turn_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    last_bought_at TEXT,
    added_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (min_stock_qty IS NULL OR par_level_qty IS NULL OR par_level_qty >= min_stock_qty)
);

CREATE INDEX idx_consumables_status ON consumables(house_id, status);
CREATE INDEX idx_consumables_barcode ON consumables(barcode_ean) WHERE barcode_ean IS NOT NULL;

CREATE TABLE consumable_purchases (
    id TEXT PRIMARY KEY,
    consumable_id TEXT NOT NULL
        REFERENCES consumables(id) ON DELETE RESTRICT,
    bought_by_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    amount_cents INTEGER CHECK (amount_cents IS NULL OR amount_cents >= 0),
    currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'),
    funding_source TEXT NOT NULL DEFAULT 'equal_split'
        CHECK (funding_source IN ('equal_split', 'house_kitty', 'turn_rotation_no_ledger')),
    receipt_attachment_id TEXT
        REFERENCES bill_attachments(id) ON DELETE SET NULL,
    journal_entry_id TEXT
        REFERENCES journal_entries(id) ON DELETE RESTRICT,
    purchased_at TEXT NOT NULL,
    notes TEXT
);

CREATE INDEX idx_consumable_purchases_item
    ON consumable_purchases(consumable_id, purchased_at DESC);
CREATE INDEX idx_consumable_purchases_resident
    ON consumable_purchases(bought_by_resident_id);
CREATE INDEX idx_consumable_purchases_receipt_attachment
    ON consumable_purchases(receipt_attachment_id);

CREATE TABLE maintenance_tickets (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    reported_by_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    description TEXT NOT NULL,
    category TEXT NOT NULL
        CHECK (category IN ('plumbing', 'electrical', 'appliance', 'structural', 'pest', 'internet', 'other')),
    location TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'normal'
        CHECK (severity IN ('urgent', 'high', 'normal', 'low')),
    status TEXT NOT NULL DEFAULT 'REPORTED'
        CHECK (status IN ('REPORTED', 'TRIAGED', 'LANDLORD_NOTIFIED', 'TRADIE_SCHEDULED', 'RESOLVED', 'CLOSED')),
    timeline_json TEXT NOT NULL DEFAULT '[]',
    landlord_notified_at TEXT,
    tradie_scheduled_at TEXT,
    resolved_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_maintenance_status_sev
    ON maintenance_tickets(house_id, status, severity);

CREATE TABLE house_rules (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    version INTEGER NOT NULL CHECK (version >= 1),
    title TEXT NOT NULL,
    body_markdown TEXT NOT NULL,
    is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
    created_by_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL,
    UNIQUE (house_id, version)
);

CREATE TABLE house_rule_acknowledgements (
    house_rule_id TEXT NOT NULL
        REFERENCES house_rules(id) ON DELETE CASCADE,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    acknowledged_at TEXT NOT NULL,
    PRIMARY KEY (house_rule_id, resident_id)
);

CREATE TABLE announcements (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    author_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    body_markdown TEXT NOT NULL,
    is_pinned INTEGER NOT NULL DEFAULT 0 CHECK (is_pinned IN (0, 1)),
    show_on_kiosk INTEGER NOT NULL DEFAULT 1 CHECK (show_on_kiosk IN (0, 1)),
    expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE polls (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    created_by_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    description TEXT,
    ballot_type TEXT NOT NULL DEFAULT 'named'
        CHECK (ballot_type IN ('named', 'anonymous_ballot')),
    options_json TEXT NOT NULL,
    quorum_bps INTEGER NOT NULL DEFAULT 7500
        CHECK (quorum_bps BETWEEN 1 AND 10000),
    tie_break_rule TEXT NOT NULL DEFAULT 'status_quo_wins'
        CHECK (tie_break_rule IN ('status_quo_wins', 'reopen_discussion')),
    show_on_kiosk INTEGER NOT NULL DEFAULT 1 CHECK (show_on_kiosk IN (0, 1)),
    status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'CLOSED', 'QUORUM_NOT_MET', 'CANCELLED')),
    closes_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE poll_participations (
    poll_id TEXT NOT NULL
        REFERENCES polls(id) ON DELETE CASCADE,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    voted_at TEXT NOT NULL,
    PRIMARY KEY (poll_id, resident_id)
);

CREATE TABLE poll_votes (
    id TEXT PRIMARY KEY,
    poll_id TEXT NOT NULL
        REFERENCES polls(id) ON DELETE CASCADE,
    resident_id TEXT
        REFERENCES residents(id) ON DELETE RESTRICT,
    option_id TEXT NOT NULL,
    cast_at TEXT NOT NULL
);

CREATE INDEX idx_poll_votes_poll ON poll_votes(poll_id);
CREATE UNIQUE INDEX uq_poll_votes_named_voter
    ON poll_votes(poll_id, resident_id)
    WHERE resident_id IS NOT NULL;

CREATE TRIGGER trg_poll_votes_ballot_type_insert
BEFORE INSERT ON poll_votes
BEGIN
    SELECT RAISE(ABORT, 'ANONYMOUS_BALLOT_MUST_OMIT_RESIDENT_ID')
    WHERE NEW.resident_id IS NOT NULL
      AND (SELECT ballot_type FROM polls WHERE id = NEW.poll_id) = 'anonymous_ballot';
    SELECT RAISE(ABORT, 'NAMED_BALLOT_REQUIRES_RESIDENT_ID')
    WHERE NEW.resident_id IS NULL
      AND (SELECT ballot_type FROM polls WHERE id = NEW.poll_id) = 'named';
END;

CREATE TRIGGER trg_poll_votes_ballot_type_update
BEFORE UPDATE OF poll_id, resident_id ON poll_votes
BEGIN
    SELECT RAISE(ABORT, 'ANONYMOUS_BALLOT_MUST_OMIT_RESIDENT_ID')
    WHERE NEW.resident_id IS NOT NULL
      AND (SELECT ballot_type FROM polls WHERE id = NEW.poll_id) = 'anonymous_ballot';
    SELECT RAISE(ABORT, 'NAMED_BALLOT_REQUIRES_RESIDENT_ID')
    WHERE NEW.resident_id IS NULL
      AND (SELECT ballot_type FROM polls WHERE id = NEW.poll_id) = 'named';
END;

CREATE TRIGGER trg_polls_ballot_type_lock
BEFORE UPDATE OF ballot_type ON polls
WHEN NEW.ballot_type IS NOT OLD.ballot_type
 AND (
     EXISTS (SELECT 1 FROM poll_votes WHERE poll_id = NEW.id)
     OR EXISTS (SELECT 1 FROM poll_participations WHERE poll_id = NEW.id)
 )
BEGIN
    SELECT RAISE(ABORT, 'POLL_BALLOT_TYPE_LOCKED_AFTER_VOTE');
END;

CREATE TABLE house_calendar_events (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    description TEXT,
    event_type TEXT NOT NULL
        CHECK (event_type IN (
            'overnight_guest', 'gathering', 'quiet_hours', 'routine_inspection',
            'bin_night', 'bill_due', 'chore', 'maintenance', 'other'
        )),
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL CHECK (ends_at >= starts_at),
    all_day INTEGER NOT NULL DEFAULT 0 CHECK (all_day IN (0, 1)),
    visibility TEXT NOT NULL DEFAULT 'HOUSE'
        CHECK (visibility IN ('PUBLIC_GUEST', 'HOUSE')),
    recurrence_rrule TEXT,
    participant_resident_ids_json TEXT NOT NULL DEFAULT '[]',
    color_token TEXT,
    ha_calendar_entity_id TEXT,
    ha_calendar_event_uid TEXT,
    linked_bill_id TEXT
        REFERENCES bills(id) ON DELETE SET NULL,
    linked_chore_assignment_id TEXT
        REFERENCES chore_assignments(id) ON DELETE SET NULL,
    created_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_calendar_events_range
    ON house_calendar_events(house_id, starts_at, ends_at);
CREATE INDEX idx_calendar_events_bill
    ON house_calendar_events(linked_bill_id) WHERE linked_bill_id IS NOT NULL;
CREATE INDEX idx_calendar_events_chore
    ON house_calendar_events(linked_chore_assignment_id) WHERE linked_chore_assignment_id IS NOT NULL;

CREATE TABLE calendar_subscriptions (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE CASCADE,
    token_sha256 TEXT NOT NULL UNIQUE
        CHECK (length(token_sha256) = 64 AND token_sha256 NOT GLOB '*[^0-9a-f]*'),
    include_bills INTEGER NOT NULL DEFAULT 1 CHECK (include_bills IN (0, 1)),
    include_chores INTEGER NOT NULL DEFAULT 1 CHECK (include_chores IN (0, 1)),
    include_meals INTEGER NOT NULL DEFAULT 0 CHECK (include_meals IN (0, 1)),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    last_accessed_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_calendar_subscriptions_resident
    ON calendar_subscriptions(resident_id, is_active);

CREATE TABLE meal_plans (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    meal_date TEXT NOT NULL,
    meal_slot TEXT NOT NULL DEFAULT 'dinner'
        CHECK (meal_slot IN ('breakfast', 'lunch', 'dinner', 'prep')),
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    cook_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    participant_resident_ids_json TEXT NOT NULL DEFAULT '[]',
    ingredients_json TEXT NOT NULL DEFAULT '[]',
    recipe_url TEXT,
    linked_bill_id TEXT
        REFERENCES bills(id) ON DELETE SET NULL,
    notes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_meal_plans_date ON meal_plans(house_id, meal_date);
CREATE INDEX idx_meal_plans_linked_bill ON meal_plans(linked_bill_id);

CREATE TABLE household_assets (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
    category TEXT NOT NULL
        CHECK (category IN ('appliance', 'furniture', 'kitchen', 'electronics', 'utility_shutoff', 'tool', 'other')),
    ownership_scope TEXT NOT NULL DEFAULT 'SHARED_HOUSE'
        CHECK (ownership_scope IN ('SHARED_HOUSE', 'PERSONAL_BORROWABLE', 'PERSONAL_DO_NOT_USE', 'LANDLORD_FIXTURE')),
    owner_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    borrowing_policy TEXT NOT NULL DEFAULT 'ask_first'
        CHECK (borrowing_policy IN ('open_shared', 'ask_first', 'no_borrowing')),
    location TEXT,
    serial_number TEXT,
    purchase_date TEXT,
    purchase_cost_cents INTEGER CHECK (purchase_cost_cents IS NULL OR purchase_cost_cents >= 0),
    currency TEXT NOT NULL DEFAULT 'AUD'
        CHECK (length(currency) = 3 AND currency GLOB '[A-Z][A-Z][A-Z]'),
    warranty_expires_at TEXT,
    receipt_attachment_id TEXT
        REFERENCES bill_attachments(id) ON DELETE SET NULL,
    manual_attachment_id TEXT
        REFERENCES bill_attachments(id) ON DELETE SET NULL,
    service_interval_days INTEGER CHECK (service_interval_days IS NULL OR service_interval_days >= 1),
    next_service_due_at TEXT,
    shutoff_notes TEXT,
    buyout_rule TEXT NOT NULL DEFAULT 'none'
        CHECK (buyout_rule IN ('none', 'depreciated_split', 'original_owner_keeps', 'auction_or_donate')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (
        ownership_scope NOT IN ('PERSONAL_BORROWABLE', 'PERSONAL_DO_NOT_USE')
        OR owner_resident_id IS NOT NULL
    )
);

CREATE INDEX idx_household_assets_house ON household_assets(house_id, ownership_scope);
CREATE INDEX idx_household_assets_receipt_attachment ON household_assets(receipt_attachment_id);
CREATE INDEX idx_household_assets_manual_attachment ON household_assets(manual_attachment_id);

CREATE TABLE asset_service_logs (
    id TEXT PRIMARY KEY,
    asset_id TEXT NOT NULL
        REFERENCES household_assets(id) ON DELETE CASCADE,
    performed_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    service_date TEXT NOT NULL,
    summary TEXT NOT NULL CHECK (length(summary) BETWEEN 1 AND 500),
    cost_cents INTEGER CHECK (cost_cents IS NULL OR cost_cents >= 0),
    linked_bill_id TEXT
        REFERENCES bills(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_asset_service_logs_asset ON asset_service_logs(asset_id, service_date DESC);
CREATE INDEX idx_asset_service_logs_linked_bill ON asset_service_logs(linked_bill_id);

CREATE TABLE condition_reports (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    report_type TEXT NOT NULL
        CHECK (report_type IN ('entry_condition', 'routine_inspection', 'exit_condition', 'damage_evidence')),
    room_id TEXT
        REFERENCES rooms(id) ON DELETE SET NULL,
    area_label TEXT NOT NULL CHECK (length(area_label) BETWEEN 1 AND 160),
    condition_status TEXT NOT NULL
        CHECK (condition_status IN ('clean_undamaged', 'fair_wear', 'pre_existing_defect', 'needs_repair')),
    notes TEXT,
    photo_attachment_id TEXT
        REFERENCES bill_attachments(id) ON DELETE SET NULL,
    reported_by_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    observed_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_condition_reports_house ON condition_reports(house_id, report_type, observed_at DESC);
CREATE INDEX idx_condition_reports_photo_attachment ON condition_reports(photo_attachment_id);

CREATE TABLE bank_transaction_rules (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    owner_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 160),
    priority INTEGER NOT NULL DEFAULT 100,
    match_account_id TEXT
        REFERENCES bank_accounts(id) ON DELETE CASCADE,
    match_direction TEXT CHECK (match_direction IS NULL OR match_direction IN ('credit', 'debit')),
    match_regex TEXT NOT NULL CHECK (length(match_regex) BETWEEN 1 AND 256),
    min_amount_cents INTEGER CHECK (min_amount_cents IS NULL OR min_amount_cents >= 0),
    max_amount_cents INTEGER CHECK (max_amount_cents IS NULL OR max_amount_cents >= 0),
    action_type TEXT NOT NULL
        CHECK (action_type IN ('auto_promote_shared', 'auto_dismiss_private', 'tag_vendor', 'tag_resident')),
    target_vendor_id TEXT
        REFERENCES vendor_profiles(id) ON DELETE SET NULL,
    target_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (min_amount_cents IS NULL OR max_amount_cents IS NULL OR max_amount_cents >= min_amount_cents),
    CHECK (
        (action_type != 'tag_vendor' OR target_vendor_id IS NOT NULL)
        AND (action_type != 'tag_resident' OR target_resident_id IS NOT NULL)
    )
);

CREATE INDEX idx_bank_tx_rules_owner ON bank_transaction_rules(owner_resident_id, is_active, priority);
CREATE INDEX idx_bank_tx_rules_account ON bank_transaction_rules(match_account_id);

CREATE TABLE bank_transaction_splits (
    id TEXT PRIMARY KEY,
    bank_tx_event_id TEXT NOT NULL
        REFERENCES bank_transactions(event_id) ON DELETE CASCADE,
    split_label TEXT NOT NULL CHECK (length(split_label) BETWEEN 1 AND 200),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    visibility_scope TEXT NOT NULL DEFAULT 'PRIVATE_QUARANTINE'
        CHECK (visibility_scope IN ('PRIVATE_QUARANTINE', 'SHARED_HOUSE')),
    bill_id TEXT
        REFERENCES bills(id) ON DELETE SET NULL,
    resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_bank_tx_splits_event ON bank_transaction_splits(bank_tx_event_id);
CREATE INDEX idx_bank_tx_splits_bill ON bank_transaction_splits(bill_id);

CREATE TRIGGER trg_bank_tx_splits_enforce_insert
BEFORE INSERT ON bank_transaction_splits
BEGIN
    SELECT RAISE(ABORT, 'BANK_TX_SPLIT_REQUIRES_AUTHORITATIVE_PARENT')
    WHERE COALESCE((SELECT trust_level FROM bank_transactions WHERE event_id = NEW.bank_tx_event_id), '')
          NOT IN ('authoritative_api', 'authoritative_file');
    SELECT RAISE(ABORT, 'BANK_TX_SPLIT_EXCEEDS_PARENT_AMOUNT')
    WHERE (
        SELECT COALESCE(SUM(amount_cents), 0)
        FROM bank_transaction_splits
        WHERE bank_tx_event_id = NEW.bank_tx_event_id
    ) + NEW.amount_cents > COALESCE((SELECT amount_cents FROM bank_transactions WHERE event_id = NEW.bank_tx_event_id), -1);
END;

CREATE TRIGGER trg_bank_tx_splits_enforce_update
BEFORE UPDATE OF bank_tx_event_id, amount_cents ON bank_transaction_splits
BEGIN
    SELECT RAISE(ABORT, 'BANK_TX_SPLIT_REQUIRES_AUTHORITATIVE_PARENT')
    WHERE COALESCE((SELECT trust_level FROM bank_transactions WHERE event_id = NEW.bank_tx_event_id), '')
          NOT IN ('authoritative_api', 'authoritative_file');
    SELECT RAISE(ABORT, 'BANK_TX_SPLIT_EXCEEDS_PARENT_AMOUNT')
    WHERE (
        SELECT COALESCE(SUM(amount_cents), 0)
        FROM bank_transaction_splits
        WHERE bank_tx_event_id = NEW.bank_tx_event_id
          AND id != OLD.id
    ) + NEW.amount_cents > COALESCE((SELECT amount_cents FROM bank_transactions WHERE event_id = NEW.bank_tx_event_id), -1);
END;

CREATE TABLE inspection_checklists (
    id TEXT PRIMARY KEY,
    house_id TEXT NOT NULL DEFAULT 'default'
        REFERENCES house_settings(house_id) ON DELETE RESTRICT,
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    scheduled_at TEXT,
    calendar_event_id TEXT
        REFERENCES house_calendar_events(id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'IN_PROGRESS', 'COMPLETED')),
    created_by_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE inspection_checklist_items (
    id TEXT PRIMARY KEY,
    checklist_id TEXT NOT NULL
        REFERENCES inspection_checklists(id) ON DELETE CASCADE,
    area_name TEXT NOT NULL CHECK (length(area_name) BETWEEN 1 AND 160),
    task_description TEXT NOT NULL CHECK (length(task_description) BETWEEN 1 AND 300),
    effort_points INTEGER NOT NULL DEFAULT 2 CHECK (effort_points BETWEEN 1 AND 5),
    claimed_by_resident_id TEXT
        REFERENCES residents(id) ON DELETE SET NULL,
    is_done INTEGER NOT NULL DEFAULT 0 CHECK (is_done IN (0, 1)),
    completed_at TEXT,
    photo_attachment_id TEXT
        REFERENCES bill_attachments(id) ON DELETE SET NULL
);

CREATE INDEX idx_inspection_items_checklist ON inspection_checklist_items(checklist_id, is_done);
CREATE INDEX idx_inspection_items_photo_attachment ON inspection_checklist_items(photo_attachment_id);

CREATE TABLE bill_comments (
    id TEXT PRIMARY KEY,
    bill_id TEXT NOT NULL
        REFERENCES bills(id) ON DELETE CASCADE,
    author_resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 2000),
    created_at TEXT NOT NULL
);

CREATE INDEX idx_bill_comments_bill ON bill_comments(bill_id, created_at);

CREATE TABLE pending_action_queue (
    id TEXT PRIMARY KEY,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE RESTRICT,
    domain TEXT NOT NULL
        CHECK (domain IN ('BILL', 'PAY', 'PAYMENT', 'CHORE', 'SETTLE', 'CDR', 'BANK', 'PRIVACY')),
    entity_id TEXT NOT NULL,
    entity_version INTEGER NOT NULL DEFAULT 1 CHECK (entity_version >= 1),
    notification_tag TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    actions_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'RESOLVED', 'EXPIRED', 'DISMISSED')),
    resolved_action_id TEXT,
    resolved_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (resident_id, domain, entity_id, entity_version)
);

CREATE TABLE client_idempotency_keys (
    id TEXT PRIMARY KEY,
    resident_id TEXT NOT NULL
        REFERENCES residents(id) ON DELETE CASCADE,
    endpoint TEXT NOT NULL CHECK (length(endpoint) BETWEEN 1 AND 200),
    idempotency_key TEXT NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 128),
    response_status INTEGER NOT NULL CHECK (response_status BETWEEN 200 AND 599),
    resource_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (resident_id, endpoint, idempotency_key)
);

-- ============================================================================
-- DOMAIN 6: IMMUTABLE APPEND-ONLY AUDIT LOG (VERBATIM FROM docs/04 §5.1)
-- ============================================================================

CREATE TABLE audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_utc TEXT NOT NULL,
    actor_ha_user_id TEXT,
    actor_resident_id TEXT,
    actor_display_name TEXT NOT NULL,
    auth_channel TEXT NOT NULL CHECK (
        auth_channel IN ('ingress', 'external_portal', 'actionable_notification', 'webhook', 'mqtt', 'system_scheduler')
    ),
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    diff_json TEXT NOT NULL DEFAULT '{}',
    prev_hash TEXT NOT NULL,
    event_hash TEXT NOT NULL
);

CREATE INDEX idx_audit_events_timestamp ON audit_events(timestamp_utc DESC);
CREATE INDEX idx_audit_events_entity ON audit_events(entity_type, entity_id);
CREATE INDEX idx_audit_events_actor ON audit_events(actor_resident_id, timestamp_utc DESC);
CREATE INDEX idx_audit_events_action ON audit_events(action, timestamp_utc DESC);

CREATE TRIGGER trg_audit_events_no_update
BEFORE UPDATE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit_events is immutable: UPDATE forbidden');
END;

CREATE TRIGGER trg_audit_events_no_delete
BEFORE DELETE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'audit_events is immutable: DELETE forbidden');
END;

-- Defense-in-depth BEFORE INSERT anti-REPLACE guard (blocks INSERT OR REPLACE /
-- REPLACE INTO even if an external SQLite connection omits PRAGMA recursive_triggers = ON)
CREATE TRIGGER trg_audit_events_no_replace
BEFORE INSERT ON audit_events
WHEN NEW.id IS NOT NULL AND EXISTS (SELECT 1 FROM audit_events WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'audit_events is immutable: REPLACE forbidden');
END;
