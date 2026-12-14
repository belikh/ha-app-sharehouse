"""Tests for DB PRAGMAs, schemas, AES-256-GCM vault, HMAC audit log, dual-listener auth & RBAC."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta

import cbor2
import httpx
import pytest
import uvicorn.logging
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import ValidationError
from webauthn.helpers import bytes_to_base64url

from sharehouse.api.deps import check_idempotency_key, record_idempotency_key
from sharehouse.db.engine import DatabaseManager, begin_immediate
from sharehouse.schemas import BankTransactionEvent, ExtractedBill
from sharehouse.security.auth_ingress import HaUserRecord
from sharehouse.security.auth_portal import TokenBucketRateLimiter, sha256_hex
from sharehouse.security.log_scrubber import LogScrubber, LogScrubberFilter
from sharehouse.security.rbac import maybe_auto_deactivate_former_tenant
from sharehouse.security.vault import VAULT_CATEGORIES, VaultAuthError, VaultLockedError


def _asgi_client(app, client_ip: str = "172.30.32.2", scheme: str = "http") -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=(client_ip, 50000))
    return httpx.AsyncClient(transport=transport, base_url=f"{scheme}://testserver")


# ---------------------------------------------------------------------------
# 1. Database PRAGMAs, Schema Parity & Snapshot/Checkpoint Helpers
# ---------------------------------------------------------------------------


def test_db_mandatory_pragmas_and_schema_bootstrap(tmp_path) -> None:
    db_path = tmp_path / "sharehouse.db"
    mgr = DatabaseManager(f"sqlite:///{db_path}")
    mgr.bootstrap_schema()

    with mgr.raw_connection() as conn:
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert conn.execute("PRAGMA recursive_triggers;").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous;").fetchone()[0] == 1  # NORMAL
        assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == 5000
        assert conn.execute("PRAGMA wal_autocheckpoint;").fetchone()[0] == 1000
        assert conn.execute("PRAGMA temp_store;").fetchone()[0] == 2  # MEMORY

        tables = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
        ).fetchone()[0]
        assert tables == 58
        coa = conn.execute("SELECT COUNT(*) FROM accounts;").fetchone()[0]
        assert coa == 28
        triggers = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger';"
        ).fetchone()[0]
        assert triggers == 29

    snap = tmp_path / "backup" / "snap.db"
    mgr.vacuum_into(snap)
    assert snap.exists()
    assert mgr.integrity_check() == "ok"
    assert mgr.foreign_key_check() == []
    mgr.run_migrations(backup_dir=tmp_path / "backup")
    mgr.close()


# ---------------------------------------------------------------------------
# 2. Pydantic v2 StrictInt64 & Draft 2020-12 Schema Invariants
# ---------------------------------------------------------------------------


def test_extracted_bill_strict_int_and_calendar_validation() -> None:
    base_payload = {
        "schema_version": "1.0.0",
        "vendor_name": "Origin Energy",
        "category": "electricity",
        "currency": "AUD",
        "issue_date": "2026-04-15",
        "due_date": "2026-05-06",
        "period_start": "2026-01-14",
        "period_end": "2026-04-13",
        "new_charges_cents": 42900,
        "previous_balance_cents": 0,
        "payments_received_cents": 0,
        "adjustments_credits_cents": 0,
        "tax_cents": 3900,
        "total_amount_due_cents": 42900,
        "meter_read_type": "actual",
        "payment_method": "manual",
        "extraction_tier": "template",
        "confidence_score": 0.99,
        "validation_status": "PASS",
        "payment_refs": {
            "bpay_biller_code": "14639",
            "bpay_crn": "100482910492",
            "bpay_crn_type": "fixed",
        },
    }
    bill = ExtractedBill.model_validate(base_payload)
    assert bill.new_charges_cents == 42900

    # Whole float rejected by StrictInt
    bad_float = dict(base_payload, new_charges_cents=42900.0)
    with pytest.raises(ValidationError):
        ExtractedBill.model_validate(bad_float)

    # Boolean rejected by StrictInt
    bad_bool = dict(base_payload, tax_cents=True)
    with pytest.raises(ValidationError):
        ExtractedBill.model_validate(bad_bool)

    # Impossible calendar date rejected
    bad_date = dict(base_payload, issue_date="2026-02-30")
    with pytest.raises(ValidationError):
        ExtractedBill.model_validate(bad_date)

    # BPAY CRN without crn_type rejected
    bad_refs = dict(base_payload, payment_refs={"bpay_biller_code": "14639", "bpay_crn": "12345"})
    with pytest.raises(ValidationError):
        ExtractedBill.model_validate(bad_refs)

    # subset_split without assigned_resident_ids rejected
    bad_line = dict(
        base_payload,
        line_items=[
            {
                "description": "Personal add-on",
                "charge_type": "other",
                "amount_cents": 1000,
                "allocation_mode": "subset_split",
            }
        ],
    )
    with pytest.raises(ValidationError):
        ExtractedBill.model_validate(bad_line)


def test_bank_transaction_event_invariants_i1_to_i8() -> None:
    valid_event = {
        "schema_version": "1.0.0",
        "event_id": str(uuid.uuid4()),
        "external_tx_id": "up-tx-1",
        "dedup_hash": "a" * 64,
        "source_adapter": "up_api",
        "trust_level": "authoritative_api",
        "status": "SETTLED",
        "account_id": "acct_1",
        "direction": "debit",
        "amount_cents": 18450,
        "currency": "AUD",
        "occurred_at": "2026-04-12T04:15:22Z",
        "settled_at": "2026-04-13T01:02:00Z",
        "running_balance_cents": 50000,
        "counterparty_name": "Origin Energy",
        "description": "BPAY 14639",
        "payment_rail": "bpay",
        "bpay_biller_code": "14639",
        "bpay_crn": "100482910492",
        "osko_reference": None,
        "visibility_scope": "SHARED_HOUSE",
    }
    evt = BankTransactionEvent.model_validate(valid_event)
    assert evt.amount_cents == 18450

    # I1/I2: tentative_push cannot be SHARED_HOUSE or SETTLED
    with pytest.raises(ValidationError):
        BankTransactionEvent.model_validate(
            {
                **valid_event,
                "source_adapter": "ios_shortcut",
                "trust_level": "tentative_push",
                "status": "PENDING_TENTATIVE",
                "settled_at": None,
                "visibility_scope": "SHARED_HOUSE",
            }
        )

    # I3: HELD requires settled_at=None
    with pytest.raises(ValidationError):
        BankTransactionEvent.model_validate({**valid_event, "status": "HELD"})

    # I8: verified_dkim_email with dmarc=fail rejected
    with pytest.raises(ValidationError):
        BankTransactionEvent.model_validate(
            {
                **valid_event,
                "source_adapter": "email_alert",
                "trust_level": "verified_dkim_email",
                "status": "PENDING_TENTATIVE",
                "settled_at": None,
                "email_auth": {
                    "sender_domain": "westpac.com.au",
                    "spf": "pass",
                    "dkim": "pass",
                    "dmarc": "fail",
                },
            }
        )


# ---------------------------------------------------------------------------
# 3. Vault (Key Mode 1 & 2, AAD, Masking, Log Scrubber) & Audit Hash Chain
# ---------------------------------------------------------------------------


def test_vault_key_modes_aad_and_log_scrubber(runtime_bundle) -> None:
    vault = runtime_bundle["registry"].vault
    assert len(VAULT_CATEGORIES) == 10
    assert not vault.is_locked

    meta = vault.create_secret(
        category="bank_up",
        label="Up Bank PAT",
        plaintext_value="up:yeah:super_secret_token_9876",
    )
    assert meta.masked_hint == "****9876"
    assert meta.key_version == 1

    # Log scrubber masks vaulted secrets and bearer headers
    scrubber = vault.scrubber
    assert isinstance(scrubber, LogScrubber)
    filt = LogScrubberFilter(scrubber)
    rec = logging.LogRecord(
        "test",
        logging.INFO,
        __file__,
        1,
        "Authorization: Bearer abcdef123456 token=%s",
        ("up:yeah:super_secret_token_9876",),
        None,
    )
    filt.filter(rec)
    assert "super_secret_token_9876" not in rec.msg
    assert "abcdef123456" not in rec.msg

    # Rotate secret
    rot = vault.rotate_secret(meta.id, plaintext_value="up:yeah:rotated_value_4321")
    assert rot.key_version == 2
    assert rot.masked_hint == "****4321"
    assert vault.get_secret_plaintext(meta.id) == "up:yeah:rotated_value_4321"

    # Switch to Key Mode 2 (passphrase_kek)
    vault.enable_passphrase_kek("CorrectHorseBatteryStaple123!")
    assert vault.key_mode == "passphrase_kek"
    assert not runtime_bundle["options"].resolved_master_key_path.exists()

    vault.lock()
    assert vault.is_locked
    with pytest.raises(VaultLockedError):
        vault.list_metadata()

    with pytest.raises(VaultAuthError):
        vault.unlock("WrongPassphrase123!")

    vault.unlock("CorrectHorseBatteryStaple123!")
    assert not vault.is_locked
    assert vault.get_secret_plaintext(meta.id) == "up:yeah:rotated_value_4321"


def test_audit_hash_chain_immutability_and_tamper_detection(runtime_bundle) -> None:
    db = runtime_bundle["registry"].db
    audit = runtime_bundle["registry"].audit

    with db.raw_connection() as conn:
        e1 = audit.log_event(
            conn,
            actor_ha_user_id="ha-owner-1",
            actor_resident_id="res_1",
            actor_display_name="Alice",
            auth_channel="ingress",
            action="bill.approved",
            entity_type="bill",
            entity_id="bill_1",
            diff={"client_ip": "10.0.0.5", "principal_cents": 10000},
        )
        e2 = audit.log_event(
            conn,
            actor_ha_user_id="ha-owner-1",
            actor_resident_id="res_1",
            actor_display_name="Alice",
            auth_channel="ingress",
            action="ledger.entry_posted",
            entity_type="journal_entry",
            entity_id="je_1",
            diff={"amount_cents": 10000},
        )
        assert e2.prev_hash == e1.event_hash

        verify = audit.verify_chain(conn)
        assert verify.valid is True
        assert verify.checked_rows == 2
        assert verify.head_hash == e2.event_hash

        # Member listing redacts IP metadata
        member_events = audit.list_events(
            conn,
            caller_role="member",
            caller_resident_id="res_2",
        )
        assert member_events.total == 2
        assert "10.0.0.5" not in member_events.items[1].diff_json

        # Guest forbidden
        with pytest.raises(PermissionError):
            audit.list_events(conn, caller_role="guest", caller_resident_id="res_g")

        # SQLite triggers block UPDATE / DELETE / REPLACE
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            conn.execute("UPDATE audit_events SET action = 'tampered' WHERE id = 1;")
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            conn.execute("DELETE FROM audit_events WHERE id = 1;")
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            conn.execute(
                """
                INSERT OR REPLACE INTO audit_events (
                    id, timestamp_utc, actor_display_name, auth_channel,
                    action, entity_type, entity_id, diff_json, prev_hash, event_hash
                ) VALUES (1, '2026-01-01T00:00:00Z', 'X', 'ingress', 'x', 'x', 'x', '{}', ?, ?);
                """,
                ("0" * 64, "1" * 64),
            )


# ---------------------------------------------------------------------------
# 4. Dual-Listener Isolation (:8099, :8098, :8097), Auth, RBAC & Streaming Cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ingress_listener_isolation_bootstrap_xss_and_rbac(runtime_bundle) -> None:
    ingress_app = runtime_bundle["ingress_app"]

    # Non-172.30.32.2 peer IP rejected even on /api/health
    async with _asgi_client(ingress_app, client_ip="192.168.1.50") as bad_client:
        r = await bad_client.get("/api/health")
        assert r.status_code == 403
        assert r.json()["error_code"] == "ingress_ip_rejected"

    async with _asgi_client(ingress_app, client_ip="172.30.32.2") as client:
        # Health endpoints succeed without X-Remote-User-Id
        assert (await client.get("/api/health")).status_code == 200
        assert (await client.get("/api/v1/health")).status_code == 200

        # Missing X-Remote-User-Id fails closed
        r_missing = await client.get("/api/v1/auth/me")
        assert r_missing.status_code == 401
        assert r_missing.json()["error_code"] == "missing_user_id"

        # Invalid X-Ingress-Path (trailing newline / XSS) rejected 400
        r_xss = await client.get(
            "/manifest.webmanifest",
            headers={
                "X-Remote-User-Id": "ha-owner-1",
                "X-Ingress-Path": "/api/hassio_ingress/validtok123\n<script>",
            },
        )
        assert r_xss.status_code == 400

        # Valid X-Ingress-Path populates manifest & escaped meta tag
        r_man = await client.get(
            "/manifest.webmanifest",
            headers={
                "X-Remote-User-Id": "ha-owner-1",
                "X-Ingress-Path": "/api/hassio_ingress/tok_12345678",
            },
        )
        assert r_man.status_code == 200
        assert r_man.headers["service-worker-allowed"] == "/"
        assert "private, no-store" in r_man.headers["cache-control"]
        assert r_man.json()["start_url"] == "/api/hassio_ingress/tok_12345678/"

        # Unbootstrapped non-admin cannot bootstrap
        r_non_admin_boot = await client.post(
            "/api/v1/auth/bootstrap",
            headers={"X-Remote-User-Id": "ha-member-1"},
            json={
                "house_name": "Test House",
                "default_currency": "AUD",
                "timezone": "Australia/Sydney",
                "vacancy_policy": "absorb_by_active",
            },
        )
        assert r_non_admin_boot.status_code == 403

        # HA owner bootstraps initial admin + house
        r_boot = await client.post(
            "/api/v1/auth/bootstrap",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={
                "house_name": "ShareHouse 42",
                "default_currency": "AUD",
                "timezone": "Australia/Sydney",
                "vacancy_policy": "absorb_by_active",
            },
        )
        assert r_boot.status_code == 201
        assert r_boot.json()["role"] == "admin"

        # Unmapped HA user fails closed (never auto-provisions)
        r_unmapped = await client.get(
            "/api/v1/auth/me",
            headers={
                "X-Remote-User-Id": "ha-unlinked-1",
                "X-Remote-User-Name": "alice",
            },
        )
        assert r_unmapped.status_code == 403
        assert r_unmapped.json()["error_code"] == "resident_not_linked"

        # :8098-only routes are not exposed on :8099
        r_login = await client.post(
            "/api/v1/auth/login",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"auth_method": "password"},
        )
        assert r_login.status_code == 404

        # Streaming upload > max_upload_mb (5 MiB in test fixture) returns 413
        oversized = b"0" * (5 * 1024 * 1024 + 128)
        r_413 = await client.post(
            "/api/v1/system/import-archive",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            files={"archive": ("big.sharc", oversized, "application/octet-stream")},
        )
        assert r_413.status_code == 413


@pytest.mark.asyncio
async def test_portal_isolation_csrf_ratelimit_guest_expiry_and_ha_auth(
    runtime_bundle,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = runtime_bundle["registry"].db
    ingress_app = runtime_bundle["ingress_app"]
    portal_app = runtime_bundle["portal_app"]

    # Seed admin + member + guest in DB
    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    past_iso = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO house_settings (house_id, house_name, created_at, updated_at)
            VALUES ('default', 'Portal House', ?, ?);
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO residents (id, house_id, ha_user_id, display_name, full_name, email, role, is_active, created_at, updated_at)
            VALUES ('res_admin', 'default', 'ha-owner-1', 'Alice', 'Alice Owner', 'alice@example.com', 'admin', 1, ?, ?);
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO residents (id, house_id, ha_user_id, display_name, full_name, email, role, is_active, created_at, updated_at)
            VALUES ('res_member', 'default', 'ha-member-1', 'Bob', 'Bob Member', 'bob@example.com', 'member', 1, ?, ?);
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO residents (id, house_id, ha_user_id, display_name, full_name, role, is_active, expires_at, created_at, updated_at)
            VALUES ('res_guest', 'default', 'ha-guest-1', 'Guest', 'Guest User', 'guest', 1, ?, ?, ?);
            """,
            (past_iso, now_iso, now_iso),
        )

    # Expired guest rejected on :8099 immediately
    async with _asgi_client(ingress_app, client_ip="172.30.32.2") as ingress_client:
        r_guest = await ingress_client.get(
            "/api/v1/auth/me",
            headers={"X-Remote-User-Id": "ha-guest-1"},
        )
        assert r_guest.status_code == 403
        assert r_guest.json()["error_code"] == "guest_expired"

        # Create invite for Bob
        r_inv = await ingress_client.post(
            "/api/v1/auth/invites",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"resident_id": "res_member", "role": "member", "ttl_hours": 24},
        )
        assert r_inv.status_code == 201
        invite_token = r_inv.json()["token"]

    async with _asgi_client(portal_app, client_ip="203.0.113.10", scheme="https") as portal:
        # Forged X-Remote-User-Id is unconditionally stripped on :8098
        r_spoof = await portal.get(
            "/api/v1/auth/me",
            headers={"X-Remote-User-Id": "ha-owner-1"},
        )
        assert r_spoof.status_code == 401
        assert "default-src 'self'" in r_spoof.headers["content-security-policy"]
        assert r_spoof.headers["x-content-type-options"] == "nosniff"
        assert r_spoof.headers["referrer-policy"] == "no-referrer"

        # :8099-only routes excluded from :8098
        assert (
            await portal.post("/api/v1/vault/unlock", json={"passphrase": "x" * 12})
        ).status_code == 404

        # Claim invite on :8098 with Argon2id password
        r_claim = await portal.post(
            "/api/v1/auth/invites/claim",
            json={"token": invite_token, "password": "MyStrongSharehousePassword!"},
        )
        assert r_claim.status_code == 200
        assert "sh_session" in r_claim.cookies
        set_cookie_hdr = r_claim.headers["set-cookie"].lower()
        assert "httponly" in set_cookie_hdr
        assert "secure" in set_cookie_hdr
        assert "samesite=lax" in set_cookie_hdr

        # Login with Argon2id password
        r_login = await portal.post(
            "/api/v1/auth/login",
            json={
                "auth_method": "password",
                "email": "bob@example.com",
                "password": "MyStrongSharehousePassword!",
            },
        )
        assert r_login.status_code == 200
        csrf = r_login.json()["csrf_token"]
        assert csrf

        # Member forbidden on /api/v1/vault
        assert (await portal.get("/api/v1/vault")).status_code == 403

        # Mutating verb without X-CSRF-Token rejected 403
        r_no_csrf = await portal.post("/api/v1/auth/logout")
        assert r_no_csrf.status_code == 403

        # Mutating verb with valid X-CSRF-Token succeeds
        r_logout = await portal.post(
            "/api/v1/auth/logout",
            headers={"X-CSRF-Token": csrf},
        )
        assert r_logout.status_code == 204

        # Rate limiter triggers 429 after 5 failed logins
        for _ in range(5):
            r_fail = await portal.post(
                "/api/v1/auth/login",
                json={
                    "auth_method": "password",
                    "email": "bob@example.com",
                    "password": "WrongPassword123!",
                },
            )
            assert r_fail.status_code == 401
        r_locked = await portal.post(
            "/api/v1/auth/login",
            json={
                "auth_method": "password",
                "email": "bob@example.com",
                "password": "WrongPassword123!",
            },
        )
        assert r_locked.status_code == 429

        # Verify ha_auth_api sends X-Supervisor-Token (never Authorization: Bearer)
        captured_headers: dict[str, str] = {}
        orig_post = httpx.AsyncClient.post

        class _FakeResponse:
            status_code = 200

        async def _fake_post(self, url, *args, **kwargs):
            if str(url).startswith("http://supervisor"):
                hdrs = kwargs.get("headers") or {}
                captured_headers.update({k.lower(): v for k, v in hdrs.items()})
                return _FakeResponse()
            return await orig_post(self, url, *args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)
        async with _asgi_client(portal_app, client_ip="203.0.113.11", scheme="https") as portal_ha:
            r_ha = await portal_ha.post(
                "/api/v1/auth/login",
                json={
                    "auth_method": "ha_auth_api",
                    "username": "alice",
                    "password": "ha-password",
                },
            )
            assert r_ha.status_code == 200
            assert captured_headers.get("x-supervisor-token") == "test-supervisor-token-123456"
            assert "authorization" not in captured_headers

            # Deactivated HA user in config/auth/list fails closed on ha_auth_api
            runtime_bundle["auth_cache"].seed_users(
                [
                    HaUserRecord(
                        id="ha-owner-1",
                        name="Alice Owner",
                        is_owner=True,
                        is_admin=True,
                        is_active=False,
                        username="alice",
                    )
                ]
            )
            r_ha_inactive = await portal_ha.post(
                "/api/v1/auth/login",
                json={
                    "auth_method": "ha_auth_api",
                    "username": "alice",
                    "password": "ha-password",
                },
            )
            assert r_ha_inactive.status_code == 401


@pytest.mark.asyncio
async def test_core_integration_listener_and_former_tenant_auto_deactivation(
    runtime_bundle,
) -> None:
    core_app = runtime_bundle["core_app"]
    vault = runtime_bundle["registry"].vault
    db = runtime_bundle["registry"].db

    vault.create_secret(
        category="core_integration",
        label="HACS Companion",
        plaintext_value="core_token_secret_xyz",
    )

    async with _asgi_client(core_app, client_ip="172.30.32.2") as bad_ip:
        assert (await bad_ip.get("/api/v1/health")).status_code == 403

    async with _asgi_client(core_app, client_ip="172.30.32.1") as core_client:
        assert (await core_client.get("/api/v1/health")).status_code == 200
        # Non-allowlisted routes (e.g. /api/v1/vault) are excluded from :8097
        r_vault = await core_client.get(
            "/api/v1/vault",
            headers={"Authorization": "Bearer core_token_secret_xyz"},
        )
        assert r_vault.status_code == 404

    # Former tenant auto-deactivation when balance==0 and grace elapsed
    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    move_in = (now - timedelta(days=90)).strftime("%Y-%m-%d")
    move_out = (now - timedelta(days=20)).strftime("%Y-%m-%d")
    with db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            "INSERT INTO house_settings (house_id, house_name, created_at, updated_at) VALUES ('default', 'H', ?, ?);",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO rooms (id, house_id, name, created_at, updated_at) VALUES ('room_1', 'default', 'R1', ?, ?);",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO residents (id, house_id, display_name, full_name, role, is_active, created_at, updated_at) VALUES ('res_ft', 'default', 'Former', 'Former Tenant', 'former_tenant', 1, ?, ?);",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO occupancies (id, house_id, resident_id, room_id, move_in_date, move_out_date, created_at, updated_at) VALUES ('occ_1', 'default', 'res_ft', 'room_1', ?, ?, ?, ?);",
            (move_in, move_out, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO external_sessions (
                id, resident_id, session_token_sha256, csrf_token_sha256,
                auth_method, last_seen_at, idle_expires_at, absolute_expires_at, created_at
            ) VALUES ('s1', 'res_ft', ?, ?, 'magic_link', ?, ?, ?, ?);
            """,
            (sha256_hex("tok1"), sha256_hex("csrf1"), now_iso, now_iso, now_iso, now_iso),
        )
        deactivated = maybe_auto_deactivate_former_tenant(conn, "res_ft", net_balance_cents=0)
        assert deactivated is True
        row = conn.execute("SELECT is_active FROM residents WHERE id = 'res_ft';").fetchone()
        assert int(row["is_active"]) == 0
        sess = conn.execute("SELECT revoked_at FROM external_sessions WHERE id = 's1';").fetchone()
        assert sess["revoked_at"] is not None


def _build_software_passkey_pair():
    priv = ec.generate_private_key(ec.SECP256R1())
    nums = priv.public_key().public_numbers()
    cose_key = cbor2.dumps(
        {
            1: 2,  # kty: EC2
            3: -7,  # alg: ES256
            -1: 1,  # crv: P-256
            -2: nums.x.to_bytes(32, "big"),
            -3: nums.y.to_bytes(32, "big"),
        }
    )
    cred_id = secrets.token_bytes(32)
    return priv, cose_key, cred_id


def _make_registration_attestation(
    *,
    rp_id: str,
    origin: str,
    challenge_b64: str,
    cose_key: bytes,
    cred_id: bytes,
) -> dict:
    client_data = json.dumps(
        {"type": "webauthn.create", "challenge": challenge_b64, "origin": origin}
    ).encode("utf-8")
    rp_id_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    flags = b"\x41"  # UP (0x01) + AT (0x40)
    sign_count = (0).to_bytes(4, "big")
    aaguid = b"\x00" * 16
    cred_id_len = len(cred_id).to_bytes(2, "big")
    auth_data = rp_id_hash + flags + sign_count + aaguid + cred_id_len + cred_id + cose_key
    att_obj = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
    cred_id_b64 = bytes_to_base64url(cred_id)
    return {
        "id": cred_id_b64,
        "rawId": cred_id_b64,
        "type": "public-key",
        "response": {
            "clientDataJSON": bytes_to_base64url(client_data),
            "attestationObject": bytes_to_base64url(att_obj),
            "transports": ["internal"],
        },
    }


def _make_authentication_assertion(
    *,
    rp_id: str,
    origin: str,
    challenge_b64: str,
    priv: ec.EllipticCurvePrivateKey,
    cred_id: bytes,
    sign_count: int = 1,
) -> dict:
    client_data = json.dumps(
        {"type": "webauthn.get", "challenge": challenge_b64, "origin": origin}
    ).encode("utf-8")
    rp_id_hash = hashlib.sha256(rp_id.encode("utf-8")).digest()
    flags = b"\x01"  # UP
    auth_data = rp_id_hash + flags + sign_count.to_bytes(4, "big")
    client_data_hash = hashlib.sha256(client_data).digest()
    sig = priv.sign(auth_data + client_data_hash, ec.ECDSA(hashes.SHA256()))
    cred_id_b64 = bytes_to_base64url(cred_id)
    return {
        "id": cred_id_b64,
        "rawId": cred_id_b64,
        "type": "public-key",
        "response": {
            "clientDataJSON": bytes_to_base64url(client_data),
            "authenticatorData": bytes_to_base64url(auth_data),
            "signature": bytes_to_base64url(sig),
        },
    }


@pytest.mark.asyncio
async def test_passkey_webauthn_registration_login_replay_and_magic_link(runtime_bundle) -> None:
    db = runtime_bundle["registry"].db
    registry = runtime_bundle["registry"]
    ingress_app = runtime_bundle["ingress_app"]
    portal_app = runtime_bundle["portal_app"]

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            "INSERT INTO house_settings (house_id, house_name, created_at, updated_at) VALUES ('default', 'Passkey House', ?, ?);",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO residents (id, house_id, ha_user_id, display_name, full_name, email, role, is_active, created_at, updated_at) VALUES ('res_admin', 'default', 'ha-owner-1', 'Alice', 'Alice', 'alice@example.com', 'admin', 1, ?, ?);",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO residents (id, house_id, ha_user_id, display_name, full_name, email, role, is_active, created_at, updated_at) VALUES ('res_bob', 'default', NULL, 'Bob', 'Bob', 'bob@example.com', 'member', 1, ?, ?);",
            (now_iso, now_iso),
        )

    async with _asgi_client(ingress_app, client_ip="172.30.32.2") as ingress:
        r_inv = await ingress.post(
            "/api/v1/auth/invites",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            json={"resident_id": "res_bob", "role": "member", "ttl_hours": 24},
        )
        assert r_inv.status_code == 201
        inv_tok = r_inv.json()["token"]

    async with _asgi_client(portal_app, client_ip="203.0.113.42", scheme="https") as portal:
        # Claiming invite on :8098 without password or webauthn_attestation fails 400
        r_empty_claim = await portal.post("/api/v1/auth/invites/claim", json={"token": inv_tok})
        assert r_empty_claim.status_code == 400

        # Generate WebAuthn registration challenge
        r_reg_opts = await portal.post(
            "/api/v1/auth/passkey/options",
            json={"flow": "register", "email": "bob@example.com"},
        )
        assert r_reg_opts.status_code == 200
        reg_challenge = r_reg_opts.json()["challenge"]
        rp_id = r_reg_opts.json()["rp_id"]

        priv, cose_key, cred_id = _build_software_passkey_pair()
        attestation = _make_registration_attestation(
            rp_id=rp_id,
            origin="https://testserver",
            challenge_b64=reg_challenge,
            cose_key=cose_key,
            cred_id=cred_id,
        )

        # Claim invite with genuine WebAuthn attestation
        r_claim = await portal.post(
            "/api/v1/auth/invites/claim",
            json={"token": inv_tok, "webauthn_attestation": attestation},
        )
        assert r_claim.status_code == 200

        # Forged assertion without signature/challenge fails 401
        r_forge = await portal.post(
            "/api/v1/auth/login",
            json={
                "auth_method": "passkey",
                "webauthn_assertion": {"id": bytes_to_base64url(cred_id)},
            },
        )
        assert r_forge.status_code == 401

        # Request authentication challenge & sign legitimately
        r_auth_opts = await portal.post(
            "/api/v1/auth/passkey/options",
            json={"flow": "authenticate", "email": "bob@example.com"},
        )
        assert r_auth_opts.status_code == 200
        auth_challenge = r_auth_opts.json()["challenge"]

        assertion = _make_authentication_assertion(
            rp_id=rp_id,
            origin="https://testserver",
            challenge_b64=auth_challenge,
            priv=priv,
            cred_id=cred_id,
            sign_count=1,
        )
        r_pass_login = await portal.post(
            "/api/v1/auth/login",
            json={"auth_method": "passkey", "webauthn_assertion": assertion},
        )
        assert r_pass_login.status_code == 200

        # Replaying the same assertion fails 401 (single-use challenge consumed)
        r_replay = await portal.post(
            "/api/v1/auth/login",
            json={"auth_method": "passkey", "webauthn_assertion": assertion},
        )
        assert r_replay.status_code == 401

        # Magic-link dispatch hook + verify + single-use replay rejection
        sent_tokens: list[tuple[str, str]] = []
        registry.extra["magic_link_sender"] = lambda *, to_email, token, resident_id: (
            sent_tokens.append((to_email, token))
        )
        r_ml_req = await portal.post(
            "/api/v1/auth/magic-link/request",
            json={"email": "bob@example.com"},
        )
        assert r_ml_req.status_code == 202
        assert r_ml_req.json() == {"accepted": True}
        assert len(sent_tokens) == 1
        ml_tok = sent_tokens[0][1]

        r_ml_ver = await portal.post("/api/v1/auth/magic-link/verify", json={"token": ml_tok})
        assert r_ml_ver.status_code == 200
        r_ml_replay = await portal.post("/api/v1/auth/magic-link/verify", json={"token": ml_tok})
        assert r_ml_replay.status_code == 410


@pytest.mark.asyncio
async def test_archive_export_import_roundtrip_and_security_hardening(runtime_bundle) -> None:
    db = runtime_bundle["registry"].db
    vault = runtime_bundle["registry"].vault
    audit = runtime_bundle["registry"].audit
    ingress_app = runtime_bundle["ingress_app"]
    portal_app = runtime_bundle["portal_app"]

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            "INSERT INTO house_settings (house_id, house_name, created_at, updated_at) VALUES ('default', 'Archive House', ?, ?);",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO residents (id, house_id, ha_user_id, display_name, full_name, role, is_active, created_at, updated_at) VALUES ('res_admin', 'default', 'ha-owner-1', 'Alice', 'Alice', 'admin', 1, ?, ?);",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO rooms (id, house_id, name, created_at, updated_at) VALUES ('room_main', 'default', 'Main Room', ?, ?);",
            (now_iso, now_iso),
        )
        audit.log_event(
            conn,
            actor_ha_user_id="ha-owner-1",
            actor_resident_id="res_admin",
            actor_display_name="Alice",
            auth_channel="ingress",
            action="resident.onboarded",
            entity_type="resident",
            entity_id="res_admin",
            diff={"bootstrap": True},
            in_existing_transaction=True,
        )
        # Non-resident idempotency actor (e.g. core_integration) must not raise FK IntegrityError
        record_idempotency_key(
            conn,
            resident_id="core_integration",
            endpoint="/api/v1/consumables",
            idempotency_key="idem-core-1",
            response_status=201,
            resource_id="item_1",
        )
        assert (
            check_idempotency_key(
                conn,
                resident_id="core_integration",
                endpoint="/api/v1/consumables",
                idempotency_key="idem-core-1",
            )
            is None
        )

    async with _asgi_client(ingress_app, client_ip="172.30.32.2") as ingress:
        # Explicit /index.html goes through templated response (no-store + escaped ingress path)
        r_idx = await ingress.get(
            "/index.html",
            headers={
                "X-Remote-User-Id": "ha-owner-1",
                "X-Ingress-Path": "/api/hassio_ingress/tok_12345678",
            },
        )
        assert r_idx.status_code == 200
        assert "/api/hassio_ingress/tok_12345678" in r_idx.text
        assert "private, no-store" in r_idx.headers["cache-control"]

        # Export archive using vault key (creates sys_archive_export_key in portal_signing)
        r_exp = await ingress.get(
            "/api/v1/system/export-archive",
            headers={"X-Remote-User-Id": "ha-owner-1"},
        )
        assert r_exp.status_code == 200
        archive_bytes = r_exp.content

        # sys_archive_export_key MUST NOT work as a Bearer token on :8098
        export_key_hex = vault.get_secret_plaintext("sys_archive_export_key")
        async with _asgi_client(portal_app, client_ip="203.0.113.55", scheme="https") as portal:
            r_bad_bearer = await portal.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {export_key_hex}"},
            )
            assert r_bad_bearer.status_code == 401

            # Explicit kiosk_ secret works on /api/v1/auth/me, rejected on /api/v1/vault
            vault.create_secret(
                category="portal_signing",
                label="kiosk: Kitchen Tablet",
                plaintext_value="kiosk_secret_token_9999",
                secret_id="kiosk_wall_1",
            )
            r_kiosk_me = await portal.get(
                "/api/v1/auth/me",
                headers={"Authorization": "Bearer kiosk_secret_token_9999"},
            )
            assert r_kiosk_me.status_code == 200
            r_kiosk_vault = await portal.get(
                "/api/v1/vault",
                headers={"Authorization": "Bearer kiosk_secret_token_9999"},
            )
            assert r_kiosk_vault.status_code == 403

        # Delete room_main, then restore via import-archive(dry_run=false)
        with db.raw_connection() as conn, begin_immediate(conn):
            conn.execute("DELETE FROM rooms WHERE id = 'room_main';")

        r_imp = await ingress.post(
            "/api/v1/system/import-archive",
            headers={"X-Remote-User-Id": "ha-owner-1"},
            files={"archive": ("backup.sharc", archive_bytes, "application/octet-stream")},
            data={"dry_run": "false"},
        )
        assert r_imp.status_code == 200
        assert r_imp.json()["verified"] is True
        assert r_imp.json()["restored"] is True

        with db.raw_connection() as conn:
            restored_room = conn.execute(
                "SELECT name FROM rooms WHERE id = 'room_main';"
            ).fetchone()
            assert restored_room is not None
            assert restored_room["name"] == "Main Room"
            assert audit.verify_chain(conn).valid is True


def test_rate_limiter_bounded_and_log_scrubber_exc_info(runtime_bundle) -> None:
    limiter = TokenBucketRateLimiter(max_attempts=5, window_seconds=900, max_keys=5)
    for i in range(100):
        assert limiter.is_limited(f"unseen_{i}") is False
    assert len(limiter._attempts) == 0

    for i in range(20):
        limiter.record_failure(f"attacker_{i}")
    assert len(limiter._attempts) <= 5

    # LogScrubberFilter scrubs secrets inside exception tracebacks
    scrubber = LogScrubber()
    scrubber.register_secret("top_secret_vault_value_xyz")
    filt = LogScrubberFilter(scrubber)
    formatter = logging.Formatter("%(levelname)s %(message)s")
    try:
        raise RuntimeError(
            "Upstream failure Authorization: Bearer tok_leak_123456 "
            "password=raw_pass_9876 secret=top_secret_vault_value_xyz"
        )
    except RuntimeError as exc:
        rec = logging.LogRecord(
            "test",
            logging.ERROR,
            __file__,
            1,
            "Unhandled error",
            (),
            (type(exc), exc, exc.__traceback__),
        )
    filt.filter(rec)
    formatted = formatter.format(rec)
    assert "tok_leak_123456" not in formatted
    assert "raw_pass_9876" not in formatted
    assert "top_secret_vault_value_xyz" not in formatted

    # delete_secret checks _require_dek() when Key Mode 2 vault is locked
    vault = runtime_bundle["registry"].vault
    vault.enable_passphrase_kek("PassphraseLongEnough123!")
    vault.lock()
    with pytest.raises(VaultLockedError):
        vault.delete_secret("nonexistent")


def test_log_scrubber_preserves_uvicorn_access_formatter_and_scrubs_args() -> None:
    scrubber = LogScrubber()
    scrubber.register_secret("vault_access_secret_4321")
    filt = LogScrubberFilter(scrubber)
    access_formatter = uvicorn.logging.AccessFormatter(
        fmt='%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
        use_colors=False,
    )

    # 1. Clean watchdog GET /api/health 5-tuple formats without ValueError
    health_rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("172.30.32.2:54321", "GET", "/api/health", "1.1", 200),
        None,
    )
    assert filt.filter(health_rec) is True
    assert filt.filter(health_rec) is True  # idempotent across propagated loggers/handlers
    assert isinstance(health_rec.args, tuple)
    assert len(health_rec.args) == 5
    assert health_rec.args[4] == 200
    health_line = access_formatter.format(health_rec)
    assert '172.30.32.2:54321 - "GET /api/health HTTP/1.1" 200 OK' in health_line

    # 2. Secrets in access log path/query are scrubbed while preserving 5-tuple unpacking
    secret_rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        (
            "172.30.32.2:54322",
            "GET",
            "/api/v1/calendar/vault_access_secret_4321/feed.ics?access_token=tok_leak_9876",
            "1.1",
            200,
        ),
        None,
    )
    assert filt.filter(secret_rec) is True
    assert isinstance(secret_rec.args, tuple)
    assert len(secret_rec.args) == 5
    secret_line = access_formatter.format(secret_rec)
    assert "vault_access_secret_4321" not in secret_line
    assert "tok_leak_9876" not in secret_line
    assert "200 OK" in secret_line
    assert "[REDACTED]" in secret_line

    # 3. Mapping record.args preserves dict structure and numeric values while scrubbing secrets
    dict_rec = logging.LogRecord(
        "sharehouse",
        logging.INFO,
        __file__,
        1,
        "user=%(user)s token=%(tok)s status=%(status)d",
        {"user": "alice", "tok": "up:yeah:dict_secret_9876", "status": 201},
        None,
    )
    assert filt.filter(dict_rec) is True
    assert isinstance(dict_rec.args, dict)
    assert dict_rec.args["status"] == 201
    dict_msg = dict_rec.getMessage()
    assert "dict_secret_9876" not in dict_msg
    assert "user=alice" in dict_msg
    assert "status=201" in dict_msg

    # 4. Cross-boundary secrets split across msg and args never leak or raise TypeError
    bearer_rec = logging.LogRecord(
        "sharehouse",
        logging.INFO,
        __file__,
        1,
        "Authorization: Bearer %s",
        ("unregistered_bearer_9876",),
        None,
    )
    assert filt.filter(bearer_rec) is True
    bearer_msg = bearer_rec.getMessage()
    assert "unregistered_bearer_9876" not in bearer_msg
    assert "Bearer [REDACTED]" in bearer_msg

    password_rec = logging.LogRecord(
        "sharehouse",
        logging.INFO,
        __file__,
        1,
        "Login failed password=%s",
        ("raw_pass_9876",),
        None,
    )
    assert filt.filter(password_rec) is True
    password_msg = password_rec.getMessage()
    assert "raw_pass_9876" not in password_msg
    assert "[REDACTED]" in password_msg
