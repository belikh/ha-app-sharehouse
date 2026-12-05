"""Tests for M4 banking adapters, ASIC Clause 12.2 ban, SHA-256 dedup, webhooks & file importers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from sharehouse.banking.base import (
    ScreenScrapingForbiddenError,
    WebhookQuotaExceededError,
    WebhookSignatureError,
    assert_adapter_allowed,
)
from sharehouse.banking.bus import ingest_bank_events
from sharehouse.banking.cdr_bridges import (
    BankSyncAdapter,
    PocketSmithAdapter,
    RedbarkAdapter,
    SimpleFinAdapter,
    check_cdr_consent_watchdog,
)
from sharehouse.banking.dedup import (
    compute_alert_dedup_hash,
    compute_api_dedup_hash,
    compute_file_dedup_hashes,
    compute_mobile_push_dedup_hash,
)
from sharehouse.banking.email_alert_parser import parse_bank_alert_email
from sharehouse.banking.file_importers import (
    CsvImportAdapter,
    OfxImportAdapter,
    detect_csv_preset,
    parse_pdf_statement_bytes,
    scan_bank_import_watch_folder,
)
from sharehouse.banking.mobile_push import (
    UnapprovedPushPackageError,
    normalize_mobile_push_payload,
)
from sharehouse.banking.up_api import (
    UpBankAdapter,
    encode_up_query_params,
    normalize_up_transaction,
)
from sharehouse.db.engine import begin_immediate
from sharehouse.schemas.banking import BankTransactionEvent

INGRESS_HEADERS = {
    "X-Remote-User-Id": "ha-owner-1",
    "X-Ingress-Path": "/api/hassio_ingress/abcdefgh12345678",
}


def _bootstrap_admin_and_member(bundle: dict[str, Any]) -> tuple[TestClient, TestClient]:
    ingress = TestClient(bundle["ingress_app"], client=("172.30.32.2", 50000))
    portal = TestClient(bundle["portal_app"], client=("198.51.100.10", 50000))

    r = ingress.post(
        "/api/v1/auth/bootstrap",
        headers=INGRESS_HEADERS,
        json={
            "house_name": "42 Maple St",
            "default_currency": "AUD",
            "timezone": "Australia/Sydney",
            "vacancy_policy": "absorb_by_active",
        },
    )
    assert r.status_code == 201, r.text

    # Add member resident for RBAC tests
    registry = bundle["registry"]
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name,
                role, is_active, created_at, updated_at
            ) VALUES ('res_bob', 'default', 'ha-member-1', 'Bob', 'Bob Chen', 'member', 1, ?, ?);
            """,
            (now_iso, now_iso),
        )
    return ingress, portal


def _make_statement_pdf(lines: list[str], password: str | None = None) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 780
    for ln in lines:
        c.drawString(40, y, ln)
        y -= 18
    c.save()
    raw = buf.getvalue()
    if password:
        import pikepdf

        out = io.BytesIO()
        with pikepdf.open(io.BytesIO(raw)) as pdf:
            pdf.save(
                out,
                encryption=pikepdf.Encryption(owner=password, user=password, R=4),
            )
        return out.getvalue()
    return raw


# ---------------------------------------------------------------------------
# 1. Screen-Scraping Ban & Dedup Hash Exact Vectors
# ---------------------------------------------------------------------------


def test_screen_scraping_adapters_forbidden(runtime_bundle: dict[str, Any]) -> None:
    for banned in (
        "plaid",
        "gocardless",
        "akahu",
        "buxfer",
        "frollo",
        "screen_scrape",
        "screen_scraper",
    ):
        with pytest.raises(ScreenScrapingForbiddenError):
            assert_adapter_allowed(banned)

    ingress, _ = _bootstrap_admin_and_member(runtime_bundle)
    for banned in ("plaid", "buxfer", "screen_scraper"):
        resp = ingress.post(
            "/api/v1/banking/connections",
            headers=INGRESS_HEADERS,
            json={
                "source_adapter": banned,
                "institution_name": "Evil Scraper",
                "label": "Bad",
            },
        )
        assert resp.status_code == 422


def test_canonical_dedup_hash_vectors_match_schema_examples() -> None:
    # CommBank CSV duplicate $250 Rent rows from specs/bank-transaction-event.schema.json
    rows = [
        {
            "iso_date": "2026-04-01",
            "direction": "credit",
            "amount_cents": 25000,
            "description": "Rent",
            "running_balance_cents": 125000,
        },
        {
            "iso_date": "2026-04-01",
            "direction": "credit",
            "amount_cents": 25000,
            "description": "Rent",
            "running_balance_cents": 150000,
        },
    ]
    hashes = compute_file_dedup_hashes("acct_cba_house_01", rows)
    assert hashes[0] == (
        "33291f1f0ac6934f8d57c7876b47c0bbc4355ca199ff7b516d2d4ef5d1885e59",
        0,
    )
    assert hashes[1] == (
        "bd19f46b9cff4bba42ec1f27fe22adfd5c4c891ef46b3ffdcdcd5619ed14e8fc",
        0,
    )

    # Balance-less ANZ CSV collision protection via occurrence_index
    anz_rows = [
        {
            "iso_date": "2026-04-01",
            "direction": "credit",
            "amount_cents": 25000,
            "description": "Rent",
            "running_balance_cents": None,
        },
        {
            "iso_date": "2026-04-01",
            "direction": "credit",
            "amount_cents": 25000,
            "description": "Rent",
            "running_balance_cents": None,
        },
    ]
    anz_hashes = compute_file_dedup_hashes("acct_anz_01", anz_rows)
    assert anz_hashes[0][1] == 0
    assert anz_hashes[1][1] == 1
    assert anz_hashes[0][0] != anz_hashes[1][0]

    # Email alert exact vectors
    assert (
        compute_alert_dedup_hash("acct_westpac_house_01", "<alert-20260402-001@westpac.com.au>")
        == "141b9208cee6047729ecbfc58ec80d6e8b798d17361f0ec29529586a0c647f55"
    )
    assert (
        compute_alert_dedup_hash("acct_westpac_house_01", "<spoof-991@payid-alerts-secure.example>")
        == "bb2b9c5b53a66c9d11ca841b6e1095755d6ed4dd1e87d4976870f8903b0b696c"
    )

    # API & Mobile Push deterministic hashes
    api_h = compute_api_dedup_hash("up_api", "acct_1", "tx_1")
    assert len(api_h) == 64
    push_h1 = compute_mobile_push_dedup_hash(
        "android_notification",
        "acct_1",
        "2026-04-01T10:15:30+10:00",
        "credit",
        25000,
        "Fast Transfer  Rent",
    )
    push_h2 = compute_mobile_push_dedup_hash(
        "android_notification",
        "acct_1",
        "2026-04-01T00:15:30Z",
        "credit",
        25000,
        "Fast Transfer Rent",
    )
    assert push_h1 == push_h2


# ---------------------------------------------------------------------------
# 2. Up Bank API v1 (%2B encoding, 10-webhook quota, HELD->SETTLED->DELETED, HMAC)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_up_api_encoding_quota_and_lifecycle(runtime_bundle: dict[str, Any]) -> None:
    encoded = encode_up_query_params({"filter[since]": "2026-04-01T00:00:00+10:00"})
    assert "%2B10%3A00" in encoded
    assert "+10:00" not in encoded

    # Mock transport for 10-webhook quota check + fetch_transactions
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/webhooks") and request.method == "GET":
            items = [
                {
                    "id": f"wh_{i}",
                    "attributes": {
                        "url": f"https://other{i}.example/wh",
                        "description": f"Hook {i}",
                    },
                }
                for i in range(10)
            ]
            return httpx.Response(200, json={"data": items})
        if request.url.path.endswith("/accounts/ext_up_1/transactions"):
            assert "filter%5Bsince%5D" in str(request.url) or "filter[since]" in str(request.url)
            return httpx.Response(
                200,
                headers={"X-RateLimit-Remaining": "5"},
                json={
                    "data": [
                        {
                            "id": "up-tx-zero",
                            "attributes": {
                                "status": "HELD",
                                "amount": {
                                    "currencyCode": "AUD",
                                    "value": "0.00",
                                    "valueInBaseUnits": 0,
                                },
                                "createdAt": "2026-04-12T04:00:00+10:00",
                                "description": "Card Check",
                            },
                        },
                        {
                            "id": "up-tx-1",
                            "attributes": {
                                "status": "HELD",
                                "amount": {
                                    "currencyCode": "AUD",
                                    "value": "-150.00",
                                    "valueInBaseUnits": -15000,
                                },
                                "createdAt": "2026-04-12T04:15:22+10:00",
                                "settledAt": None,
                                "description": "Ampol Petrol",
                                "message": "Fuel",
                                "rawText": "AMPOL PETROL",
                            },
                            "relationships": {"account": {"data": {"id": "ext_up_1"}}},
                        },
                    ],
                    "links": {"next": None},
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = UpBankAdapter(
            pat_token="up:yeah:test",
            bound_external_account_id="ext_up_1",
            http_client=client,
        )
        with pytest.raises(WebhookQuotaExceededError):
            await adapter.register_webhook(webhook_url="https://sharehouse.example/wh")

        evs, _cursor = await adapter.fetch_transactions(
            "acct_up_1", since=datetime(2026, 4, 1, 0, 0, tzinfo=UTC)
        )
        assert len(evs) == 1  # $0.00 skipped
        assert evs[0]["status"] == "HELD"
        assert evs[0]["amount_cents"] == 15000
        assert adapter.recommended_poll_interval_minutes == 20  # rate limit backoff

    # Test HELD -> SETTLED -> DELETED idempotent transition in DB
    ingress, portal = _bootstrap_admin_and_member(runtime_bundle)
    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=INGRESS_HEADERS,
        json={
            "source_adapter": "up_api",
            "institution_name": "Up Bank",
            "label": "Up House",
            "default_account_mode": "DEDICATED_HOUSE",
        },
    )
    assert conn_resp.status_code == 201
    conn_data = conn_resp.json()
    conn_id = conn_data["id"]
    acct_id = conn_data["accounts"][0]["id"]

    # Vault webhook secret & link to connection
    registry = runtime_bundle["registry"]
    wh_secret = "up-webhook-secret-xyz"
    sec_meta = registry.vault.create_secret(
        category="webhook_hmac", label="Up WH", plaintext_value=wh_secret
    )
    with registry.db.raw_connection() as db_conn, begin_immediate(db_conn):
        db_conn.execute(
            "UPDATE bank_connections SET webhook_vault_secret_id = ? WHERE id = ?;",
            (sec_meta.id, conn_id),
        )
        held_ev = normalize_up_transaction(
            {
                "id": "up-tx-99",
                "attributes": {
                    "status": "HELD",
                    "amount": {"currencyCode": "AUD", "valueInBaseUnits": -15000},
                    "createdAt": "2026-04-12T04:15:22+10:00",
                    "description": "Origin Energy",
                    "message": "BPAY 12345 100048291048",
                },
            },
            account_id=acct_id,
            visibility_scope="SHARED_HOUSE",
        )
        assert held_ev is not None
        ingest_bank_events(db_conn, [held_ev], auto_reconcile=False)

        settled_ev = normalize_up_transaction(
            {
                "id": "up-tx-99",
                "attributes": {
                    "status": "SETTLED",
                    "amount": {"currencyCode": "AUD", "valueInBaseUnits": -14250},
                    "createdAt": "2026-04-12T04:15:22+10:00",
                    "settledAt": "2026-04-13T01:02:00Z",
                    "description": "Origin Energy",
                    "message": "BPAY 12345 100048291048",
                },
            },
            account_id=acct_id,
            visibility_scope="SHARED_HOUSE",
        )
        assert settled_ev is not None
        ingest_bank_events(db_conn, [settled_ev], auto_reconcile=False)

        row = db_conn.execute(
            "SELECT status, amount_cents, settled_at FROM bank_transactions WHERE external_tx_id = 'up-tx-99';"
        ).fetchone()
        assert row is not None
        assert row["status"] == "SETTLED"
        assert row["amount_cents"] == 14250
        assert row["settled_at"] == "2026-04-13T01:02:00Z"

    # Webhook HMAC verification on :8098
    del_payload = json.dumps(
        {
            "data": {
                "type": "webhook-events",
                "id": "wh-evt-del-1",
                "attributes": {
                    "eventType": "TRANSACTION_DELETED",
                    "createdAt": "2026-04-14T08:30:00Z",
                },
                "relationships": {"transaction": {"data": {"id": "up-tx-99"}}},
            }
        }
    ).encode("utf-8")
    good_sig = hmac.new(wh_secret.encode("utf-8"), del_payload, hashlib.sha256).hexdigest()

    bad_resp = portal.post(
        f"/api/v1/webhooks/up-bank?connection_id={conn_id}",
        content=del_payload,
        headers={"X-Up-Authenticity-Signature": "0" * 64, "Content-Type": "application/json"},
    )
    assert bad_resp.status_code == 401

    ok_resp = portal.post(
        f"/api/v1/webhooks/up-bank?connection_id={conn_id}",
        content=del_payload,
        headers={"X-Up-Authenticity-Signature": good_sig, "Content-Type": "application/json"},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["duplicate"] is False

    # Replay returns duplicate=True
    dup_resp = portal.post(
        f"/api/v1/webhooks/up-bank?connection_id={conn_id}",
        content=del_payload,
        headers={"X-Up-Authenticity-Signature": good_sig, "Content-Type": "application/json"},
    )
    assert dup_resp.status_code == 200
    assert dup_resp.json()["duplicate"] is True

    with registry.db.raw_connection() as db_conn:
        row = db_conn.execute(
            "SELECT status FROM bank_transactions WHERE external_tx_id = 'up-tx-99';"
        ).fetchone()
        assert row is not None and row["status"] == "DELETED"


# ---------------------------------------------------------------------------
# 3. Tier 2 CDR Bridges & CDR Rule 4.14 Consent Watchdog
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cdr_bridges_webhooks_and_consent_watchdog(runtime_bundle: dict[str, Any]) -> None:
    raw_key = b"0123456789abcdef0123456789abcdef"
    whsec = "whsec_" + base64.b64encode(raw_key).decode("ascii")
    bs_adapter = BankSyncAdapter(
        api_key="bs_key", webhook_secret=whsec, internal_account_id="acct_1"
    )

    now_ts = str(int(time.time()))
    body = json.dumps(
        {
            "type": "transactions.delta",
            "data": {
                "transactions": [
                    {
                        "id": "bs_tx_1",
                        "account_id": "acct_1",
                        "amount_cents": 42300,
                        "currency": "AUD",
                        "occurred_at": "2026-04-01T00:12:45Z",
                        "settled_at": "2026-04-01T00:13:02Z",
                        "description": "Fast Transfer From ALICE SMITH SH-2026-04-RENT",
                        "counterparty_name": "ALICE SMITH",
                        "payment_rail": "npp_osko",
                        "osko_reference": "SH-2026-04-RENT",
                    }
                ]
            },
        }
    ).encode("utf-8")
    wh_id = "msg_001"
    sig_b64 = base64.b64encode(
        hmac.new(raw_key, f"{wh_id}.{now_ts}.".encode() + body, hashlib.sha256).digest()
    ).decode("ascii")

    events = await bs_adapter.parse_webhook(
        {
            "webhook-id": wh_id,
            "webhook-timestamp": now_ts,
            "webhook-signature": f"v1,{sig_b64}",
        },
        body,
    )
    assert len(events) == 1
    assert BankTransactionEvent.model_validate(events[0]).trust_level == "authoritative_api"

    # Expired replay window (>300s) rejected
    old_ts = str(int(time.time()) - 400)
    with pytest.raises(WebhookSignatureError):
        await bs_adapter.parse_webhook(
            {
                "webhook-id": wh_id,
                "webhook-timestamp": old_ts,
                "webhook-signature": f"v1,{sig_b64}",
            },
            body,
        )

    # Redbark HMAC verification
    rb_secret = "rb-secret-123"
    rb_adapter = RedbarkAdapter(
        api_key="rb_key", webhook_secret=rb_secret, internal_account_id="acct_1"
    )
    rb_body = json.dumps(
        {
            "event": "transaction.created",
            "payload": {
                "id": "rb_tx_1",
                "amount": "-50.00",
                "occurred_at": "2026-04-02T01:00:00Z",
                "settled_at": "2026-04-02T01:00:00Z",
                "description": "BPAY Origin",
            },
        }
    ).encode("utf-8")
    rb_sig = hmac.new(rb_secret.encode("utf-8"), rb_body, hashlib.sha256).hexdigest()
    rb_evs = await rb_adapter.parse_webhook({"X-Redbark-Signature": rb_sig}, rb_body)
    assert len(rb_evs) == 1
    assert rb_evs[0]["amount_cents"] == 5000

    # PocketSmith & SimpleFIN polling normalization
    def cdr_poll_handler(request: httpx.Request) -> httpx.Response:
        if "pocketsmith" in str(request.url):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 901,
                        "payee": "Aussie Broadband",
                        "amount": "-79.00",
                        "date": "2026-04-05",
                        "currency_code": "AUD",
                        "memo": "SH-2026-04-NET",
                    }
                ],
            )
        return httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "currency": "AUD",
                        "transactions": [
                            {
                                "id": "sf_1",
                                "posted": 1775000000,
                                "amount": "250.00",
                                "description": "Rent",
                                "payee": "Bob",
                            }
                        ],
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(cdr_poll_handler)) as client:
        ps = PocketSmithAdapter(developer_key="ps_k", http_client=client)
        ps_evs, _ = await ps.fetch_transactions("acct_ps")
        assert ps_evs[0]["amount_cents"] == 7900
        assert ps_evs[0]["direction"] == "debit"

        sf = SimpleFinAdapter(access_url="https://simplefin.example/api", http_client=client)
        sf_evs, _ = await sf.fetch_transactions("acct_sf")
        assert sf_evs[0]["amount_cents"] == 25000
        assert sf_evs[0]["direction"] == "credit"

    # CDR Rule 4.14 Watchdog stages: 30d -> 14d -> 7d -> 1d -> expired
    _bootstrap_admin_and_member(runtime_bundle)
    registry = runtime_bundle["registry"]
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    today = date(2026, 4, 1)
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO bank_connections (
                id, house_id, connection_owner_id, source_adapter, institution_name,
                label, status, cdr_consent_expires_at, cdr_renewal_url,
                created_at, updated_at
            ) VALUES (
                'conn_cdr_1', 'default',
                (SELECT id FROM residents WHERE role = 'admin' LIMIT 1),
                'banksync', 'CommBank', 'House CBA', 'ACTIVE',
                '2026-04-08T00:00:00Z', 'https://banksync.io/renew', ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        alerts_7d = check_cdr_consent_watchdog(conn, registry=registry, today_utc=today)
        assert len(alerts_7d) == 1
        assert alerts_7d[0]["days_remaining"] == 7
        assert alerts_7d[0]["severity"] == "warning"

        # Same day does not re-emit
        assert check_cdr_consent_watchdog(conn, registry=registry, today_utc=today) == []

        # Expiry day transitions status to CONSENT_EXPIRED
        alerts_exp = check_cdr_consent_watchdog(
            conn, registry=registry, today_utc=today + timedelta(days=7)
        )
        assert len(alerts_exp) == 1
        assert alerts_exp[0]["severity"] == "critical"
        st_row = conn.execute(
            "SELECT status, last_consent_reminder_stage FROM bank_connections WHERE id = 'conn_cdr_1';"
        ).fetchone()
        assert st_row is not None
        assert st_row["status"] == "CONSENT_EXPIRED"
        assert st_row["last_consent_reminder_stage"] == "expired"


# ---------------------------------------------------------------------------
# 4. File Importers: OFX, 7 AU CSV Presets, PDF Math Gate, Watch Folder, 413 Cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_file_importers_ofx_7_csv_presets_pdf_and_watch_folder(
    runtime_bundle: dict[str, Any], tmp_path: Path
) -> None:
    # OFX SGML
    ofx_bytes = (
        b"<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKTRANLIST>"
        b"<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20260410120000<TRNAMT>-184.50"
        b"<FITID>FITID-001<NAME>Origin Energy<MEMO>BPAY 12345 100048291048</STMTTRN>"
        b"</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"
    )
    ofx = OfxImportAdapter()
    ofx_evs = await ofx.parse_file("acct_1", "stmt.ofx", ofx_bytes)
    assert len(ofx_evs) == 1
    assert ofx_evs[0]["amount_cents"] == 18450
    assert ofx_evs[0]["external_tx_id"] == "FITID-001"
    assert BankTransactionEvent.model_validate(ofx_evs[0]).trust_level == "authoritative_file"

    # CommBank headerless reverse-chronological CSV (reversed to oldest-first)
    cba_csv = b'01/04/2026,+250.00,"Rent",+1500.00\n01/04/2026,+250.00,"Rent",+1250.00\n'
    assert detect_csv_preset(cba_csv.decode("utf-8")) == "cba_netbank_csv"
    csv_ad = CsvImportAdapter()
    cba_evs = await csv_ad.parse_file("acct_cba_house_01", "cba.csv", cba_csv)
    assert len(cba_evs) == 2
    assert cba_evs[0]["running_balance_cents"] == 125000
    assert cba_evs[1]["running_balance_cents"] == 150000
    assert (
        cba_evs[0]["dedup_hash"]
        == "33291f1f0ac6934f8d57c7876b47c0bbc4355ca199ff7b516d2d4ef5d1885e59"
    )

    # Other 6 AU CSV presets
    samples = {
        "westpac_csv": "Bank Account,Date,Narrative,Debit Amount,Credit Amount,Balance,Categories\n01,02/04/2026,Osko SH-2026-04-ELEC,,112.50,500.00,Bills\n",
        "anz_csv": "Date,Amount,Description\n02/04/2026,-45.00,Woolworths\n",
        "nab_csv": "Date,Amount,Transaction Details,Transaction Type,Merchant Name,Balance\n04 Apr 26,-88.00,BPAY 755 999111,BPAY,Telstra,912.00\n",
        "macquarie_csv": "Transaction Date,Original Description,Details,Debit,Credit,Balance\n04 Apr 2026,OSKO,SH-2026-04-NET,,79.00,1079.00\n",
        "ing_csv": "Date,Description,Credit,Debit,Balance\n05/04/2026,Rent Transfer,350.00,,1429.00\n",
        "up_csv": "Time,Payee,Description,Total (AUD)\n2026-04-06T09:00:00+10:00,Sydney Water,Bill,-64.20\n",
    }
    for expected_preset, raw_text in samples.items():
        assert detect_csv_preset(raw_text) == expected_preset
        evs = await csv_ad.parse_file(
            "acct_test", f"{expected_preset}.csv", raw_text.encode("utf-8")
        )
        assert len(evs) == 1
        assert BankTransactionEvent.model_validate(evs[0]).source_adapter == "csv_import"

    # PDF eStatement Closing-Balance Math Gate (valid vs tampered mismatch + pikepdf unlock)
    valid_pdf = _make_statement_pdf(
        [
            "Opening Balance: $1000.00",
            "01/04/2026 Rent Alice +250.00 $1250.00",
            "02/04/2026 BPAY Origin -100.00 $1150.00",
            "Closing Balance: $1150.00",
        ],
        password="secret-pdf-pass",
    )
    pdf_evs, verified = parse_pdf_statement_bytes(
        account_id="acct_pdf", content=valid_pdf, pdf_password="secret-pdf-pass"
    )
    assert verified is True
    assert len(pdf_evs) == 2
    assert pdf_evs[0]["trust_level"] == "authoritative_file"

    bad_math_pdf = _make_statement_pdf(
        [
            "Opening Balance: $1000.00",
            "01/04/2026 Rent Alice +250.00 $1250.00",
            "Closing Balance: $9999.00",
        ]
    )
    bad_evs, bad_verified = parse_pdf_statement_bytes(account_id="acct_pdf", content=bad_math_pdf)
    assert bad_verified is False
    assert bad_evs[0]["trust_level"] == "unverified_quarantine"
    assert bad_evs[0]["visibility_scope"] == "PRIVATE_QUARANTINE"

    # API import & 413 upload cap + watch folder
    ingress, _ = _bootstrap_admin_and_member(runtime_bundle)
    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=INGRESS_HEADERS,
        json={
            "source_adapter": "csv_import",
            "institution_name": "CommBank",
            "label": "CBA House",
            "default_account_mode": "DEDICATED_HOUSE",
        },
    )
    acct_id = conn_resp.json()["accounts"][0]["id"]

    too_big = b"0" * (6 * 1024 * 1024)  # max_upload_mb=5 in test fixture
    big_resp = ingress.post(
        "/api/v1/banking/imports",
        headers=INGRESS_HEADERS,
        data={"account_id": acct_id},
        files={"file": ("big.csv", too_big, "text/csv")},
    )
    assert big_resp.status_code == 413

    # Watch folder scan
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    (watch_dir / "drop.csv").write_bytes(cba_csv)
    (watch_dir / "broken.pdf").write_bytes(b"not a pdf")
    with runtime_bundle["registry"].db.raw_connection() as db_conn, begin_immediate(db_conn):
        scan_res = scan_bank_import_watch_folder(db_conn, watch_dir, default_account_id=acct_id)
    assert scan_res == {"files_processed": 1, "files_failed": 1}
    assert (watch_dir / "processed" / "drop.csv").exists()
    assert (watch_dir / "failed" / "broken.pdf.error.json").exists()


# ---------------------------------------------------------------------------
# 5. Email Alert Parser (DKIM vs Spoofed PayID) & Mobile Push Allowlist
# ---------------------------------------------------------------------------


def test_email_alert_anti_spoof_and_mobile_push_allowlist(runtime_bundle: dict[str, Any]) -> None:
    valid_alert = parse_bank_alert_email(
        account_id="acct_westpac_house_01",
        sender_address="alerts@westpac.com.au",
        sender_display_name="Westpac Alerts",
        subject="Osko Payment Received SH-2026-04-ELEC",
        body_text="A credit of $112.50 from BOB CHEN (Ref: SH-2026-04-ELEC) was deposited.",
        occurred_at_utc="2026-04-02T03:20:10Z",
        spf_result="pass",
        dkim_result="pass",
        dmarc_result="pass",
        dkim_domain="westpac.com.au",
        message_id="<alert-20260402-001@westpac.com.au>",
        account_mode="DEDICATED_HOUSE",
    )
    assert BankTransactionEvent.model_validate(valid_alert).trust_level == "verified_dkim_email"
    assert valid_alert["amount_cents"] == 11250
    assert valid_alert["osko_reference"] == "SH-2026-04-ELEC"

    # Spoofed PayID direct email MUST fail closed to unverified_quarantine
    spoof_alert = parse_bank_alert_email(
        account_id="acct_westpac_house_01",
        sender_address="noreply@payid-alerts-secure.example",
        sender_display_name="PayID Notification Service",
        subject="PayID Payment Received URGENT",
        body_text="PayID Payment Received: $450.00 has been deposited to your account.",
        occurred_at_utc="2026-04-03T06:45:00Z",
        spf_result="fail",
        dkim_result="fail",
        dmarc_result="fail",
        dkim_domain=None,
        message_id="<spoof-991@payid-alerts-secure.example>",
        account_mode="DEDICATED_HOUSE",
    )
    assert spoof_alert["trust_level"] == "unverified_quarantine"
    assert spoof_alert["visibility_scope"] == "PRIVATE_QUARANTINE"

    # Mobile push package allowlist + :8098 BearerAuth isolation
    with pytest.raises(UnapprovedPushPackageError):
        normalize_mobile_push_payload(
            source_adapter="android_notification",
            package="com.whatsapp",
            title="WhatsApp",
            text="Sent $50.00",
            timestamp_utc="2026-04-01T00:00:00Z",
            account_id="acct_1",
        )

    ingress, portal = _bootstrap_admin_and_member(runtime_bundle)
    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=INGRESS_HEADERS,
        json={
            "source_adapter": "android_notification",
            "institution_name": "CommBank",
            "label": "Phone Push",
        },
    )
    acct_id = conn_resp.json()["accounts"][0]["id"]

    registry = runtime_bundle["registry"]
    push_token = "mobile-push-bearer-token-999"
    registry.vault.create_secret(
        category="portal_signing",
        label="mobile_push:Phone",
        plaintext_value=push_token,
        secret_id="mobile_push_token_1",
    )

    # Disallowed on :8099 Ingress
    ing_push = ingress.post(
        "/api/v1/banking/mobile-push",
        headers=INGRESS_HEADERS,
        json={
            "source_adapter": "android_notification",
            "package": "com.commbank.netbank",
            "title": "CommBank",
            "text": "You received $350.00 from Alice SH-2026-04-RENT",
            "timestamp": "2026-04-01T00:10:00Z",
            "account_id": acct_id,
        },
    )
    assert ing_push.status_code in {404, 405}

    # Unapproved package on :8098 -> 422
    bad_pkg = portal.post(
        "/api/v1/banking/mobile-push",
        headers={"Authorization": f"Bearer {push_token}"},
        json={
            "source_adapter": "android_notification",
            "package": "com.whatsapp",
            "title": "Chat",
            "text": "You received $350.00",
            "timestamp": "2026-04-01T00:10:00Z",
            "account_id": acct_id,
        },
    )
    assert bad_pkg.status_code == 422

    # Valid push on :8098 -> 202 tentative_push + PRIVATE_QUARANTINE
    ok_push = portal.post(
        "/api/v1/banking/mobile-push",
        headers={"Authorization": f"Bearer {push_token}"},
        json={
            "source_adapter": "android_notification",
            "package": "com.commbank.netbank",
            "title": "CommBank",
            "text": "You received $350.00 from Alice SH-2026-04-RENT",
            "timestamp": "2026-04-01T00:10:00Z",
            "account_id": acct_id,
        },
    )
    assert ok_push.status_code == 202, ok_push.text
    ev = ok_push.json()
    assert ev["trust_level"] == "tentative_push"
    assert ev["status"] == "PENDING_TENTATIVE"
    assert ev["visibility_scope"] == "PRIVATE_QUARANTINE"


def test_up_webhook_created_settled_hydration_and_held_deleted(
    runtime_bundle: dict[str, Any],
) -> None:
    ingress, portal = _bootstrap_admin_and_member(runtime_bundle)
    registry = runtime_bundle["registry"]

    pat_sec = registry.vault.create_secret(
        category="bank_up",
        label="Up Webhook PAT",
        plaintext_value="up:yeah:webhook-test-pat",
    )
    wh_secret = "up-wh-secret-hydration"
    wh_sec = registry.vault.create_secret(
        category="webhook_hmac",
        label="Up Webhook HMAC",
        plaintext_value=wh_secret,
    )

    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=INGRESS_HEADERS,
        json={
            "source_adapter": "up_api",
            "institution_name": "Up Bank",
            "label": "Up Live Webhook",
            "vault_secret_id": pat_sec.id,
        },
    )
    assert conn_resp.status_code == 201
    conn_id = conn_resp.json()["id"]
    with registry.db.raw_connection() as db_conn, begin_immediate(db_conn):
        db_conn.execute(
            "UPDATE bank_connections SET webhook_vault_secret_id = ? WHERE id = ?;",
            (wh_sec.id, conn_id),
        )

    def _up_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/transactions/up-wh-created-1":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "type": "transactions",
                        "id": "up-wh-created-1",
                        "attributes": {
                            "status": "HELD",
                            "rawText": "COLES SUPERMARKET",
                            "description": "Coles Supermarket",
                            "amount": {"currencyCode": "AUD", "valueInBaseUnits": -8800},
                            "holdInfo": {
                                "amount": {"currencyCode": "AUD", "valueInBaseUnits": -8800}
                            },
                            "createdAt": "2026-04-15T01:00:00+10:00",
                            "settledAt": None,
                        },
                        "relationships": {"account": {"data": {"id": "up-ext-1"}}},
                    }
                },
            )
        if request.url.path == "/api/v1/transactions/up-wh-held-del":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "type": "transactions",
                        "id": "up-wh-held-del",
                        "attributes": {
                            "status": "HELD",
                            "description": "Preauth Woolworths",
                            "amount": {"currencyCode": "AUD", "valueInBaseUnits": -4500},
                            "createdAt": "2026-04-15T02:00:00+10:00",
                            "settledAt": None,
                        },
                        "relationships": {"account": {"data": {"id": "up-ext-1"}}},
                    }
                },
            )
        return httpx.Response(404)

    registry.extra["up_http_transport"] = httpx.MockTransport(_up_handler)
    try:
        # 1. TRANSACTION_CREATED -> fetches via PAT + MockTransport & persists HELD tx
        created_payload = json.dumps(
            {
                "data": {
                    "type": "webhook-events",
                    "id": "wh-created-1",
                    "attributes": {
                        "eventType": "TRANSACTION_CREATED",
                        "createdAt": "2026-04-15T01:00:01Z",
                    },
                    "relationships": {
                        "transaction": {"data": {"type": "transactions", "id": "up-wh-created-1"}}
                    },
                }
            }
        ).encode("utf-8")
        sig_created = hmac.new(
            wh_secret.encode("utf-8"), created_payload, hashlib.sha256
        ).hexdigest()
        r1 = portal.post(
            f"/api/v1/webhooks/up-bank?connection_id={conn_id}",
            content=created_payload,
            headers={
                "X-Up-Authenticity-Signature": sig_created,
                "Content-Type": "application/json",
            },
        )
        assert r1.status_code == 200, r1.text

        with registry.db.raw_connection() as db_conn:
            row = db_conn.execute(
                "SELECT status, amount_cents, description FROM bank_transactions WHERE external_tx_id = 'up-wh-created-1';"
            ).fetchone()
            assert row is not None
            assert row["status"] == "HELD"
            assert row["amount_cents"] == 8800
            assert row["description"] == "Coles Supermarket"

        # 2. TRANSACTION_SETTLED with inline JSON:API included resource (no HTTP needed)
        settled_payload = json.dumps(
            {
                "data": {
                    "type": "webhook-events",
                    "id": "wh-settled-1",
                    "attributes": {
                        "eventType": "TRANSACTION_SETTLED",
                        "createdAt": "2026-04-15T06:00:00Z",
                    },
                    "relationships": {
                        "transaction": {"data": {"type": "transactions", "id": "up-wh-created-1"}}
                    },
                },
                "included": [
                    {
                        "type": "transactions",
                        "id": "up-wh-created-1",
                        "attributes": {
                            "status": "SETTLED",
                            "rawText": "COLES SUPERMARKET SYDNEY",
                            "description": "Coles Supermarket Final",
                            "amount": {"currencyCode": "AUD", "valueInBaseUnits": -8950},
                            "createdAt": "2026-04-15T01:00:00+10:00",
                            "settledAt": "2026-04-15T06:00:00+10:00",
                        },
                        "relationships": {"account": {"data": {"id": "up-ext-1"}}},
                    }
                ],
            }
        ).encode("utf-8")
        sig_settled = hmac.new(
            wh_secret.encode("utf-8"), settled_payload, hashlib.sha256
        ).hexdigest()
        r2 = portal.post(
            f"/api/v1/webhooks/up-bank?connection_id={conn_id}",
            content=settled_payload,
            headers={
                "X-Up-Authenticity-Signature": sig_settled,
                "Content-Type": "application/json",
            },
        )
        assert r2.status_code == 200, r2.text

        with registry.db.raw_connection() as db_conn:
            row2 = db_conn.execute(
                "SELECT status, amount_cents, description, settled_at FROM bank_transactions WHERE external_tx_id = 'up-wh-created-1';"
            ).fetchone()
            assert row2 is not None
            assert row2["status"] == "SETTLED"
            assert row2["amount_cents"] == 8950
            assert row2["description"] == "Coles Supermarket Final"
            assert row2["settled_at"] is not None

        # 3. HELD -> DELETED preserves original amount_cents and description
        held_payload = json.dumps(
            {
                "data": {
                    "type": "webhook-events",
                    "id": "wh-created-del-1",
                    "attributes": {"eventType": "TRANSACTION_CREATED"},
                    "relationships": {
                        "transaction": {"data": {"type": "transactions", "id": "up-wh-held-del"}}
                    },
                }
            }
        ).encode("utf-8")
        sig_held = hmac.new(wh_secret.encode("utf-8"), held_payload, hashlib.sha256).hexdigest()
        assert (
            portal.post(
                f"/api/v1/webhooks/up-bank?connection_id={conn_id}",
                content=held_payload,
                headers={"X-Up-Authenticity-Signature": sig_held},
            ).status_code
            == 200
        )

        del_payload = json.dumps(
            {
                "data": {
                    "type": "webhook-events",
                    "id": "wh-deleted-del-1",
                    "attributes": {
                        "eventType": "TRANSACTION_DELETED",
                        "createdAt": "2026-04-15T07:00:00Z",
                    },
                    "relationships": {
                        "transaction": {"data": {"type": "transactions", "id": "up-wh-held-del"}}
                    },
                }
            }
        ).encode("utf-8")
        sig_del = hmac.new(wh_secret.encode("utf-8"), del_payload, hashlib.sha256).hexdigest()
        assert (
            portal.post(
                f"/api/v1/webhooks/up-bank?connection_id={conn_id}",
                content=del_payload,
                headers={"X-Up-Authenticity-Signature": sig_del},
            ).status_code
            == 200
        )

        with registry.db.raw_connection() as db_conn:
            del_row = db_conn.execute(
                "SELECT status, amount_cents, description FROM bank_transactions WHERE external_tx_id = 'up-wh-held-del';"
            ).fetchone()
            assert del_row is not None
            assert del_row["status"] == "DELETED"
            assert del_row["amount_cents"] == 4500
            assert del_row["description"] == "Preauth Woolworths"
    finally:
        registry.extra.pop("up_http_transport", None)


def test_corrupted_pdf_upload_returns_422_scheduler_callbacks_and_cloudflare_secret(
    runtime_bundle: dict[str, Any],
) -> None:
    ingress, portal = _bootstrap_admin_and_member(runtime_bundle)
    registry = runtime_bundle["registry"]

    # Verify scheduler callbacks wired in registry.extra
    assert callable(registry.extra.get("bank_import_watch_callback"))
    assert callable(registry.extra.get("cdr_watchdog_callback"))
    assert callable(registry.extra.get("bank_poll_callback"))

    conn_resp = ingress.post(
        "/api/v1/banking/connections",
        headers=INGRESS_HEADERS,
        json={
            "source_adapter": "pdf_import",
            "institution_name": "CommBank",
            "label": "PDF Import",
        },
    )
    acct_id = conn_resp.json()["accounts"][0]["id"]

    bad_pdf = ingress.post(
        "/api/v1/banking/imports",
        headers=INGRESS_HEADERS,
        data={"account_id": acct_id},
        files={"file": ("corrupted.pdf", b"not-a-valid-pdf-stream-at-all", "application/pdf")},
    )
    assert bad_pdf.status_code == 422

    # Cloudflare deterministic secret matching (ignores unrelated webhook_hmac secrets)
    registry.vault.create_secret(
        category="webhook_hmac",
        label="Some Other Webhook",
        plaintext_value="wrong-unrelated-secret",
        secret_id="sec_other_webhook_hmac",
    )
    cf_secret = "cf-deterministic-secret-abc"
    registry.vault.create_secret(
        category="webhook_hmac",
        label="Cloudflare Email Worker",
        plaintext_value=cf_secret,
        secret_id="sys_cloudflare_webhook_hmac",
    )
    now_ts = str(int(time.time()))
    email_body = json.dumps(
        {
            "message_id": "<cf-test-1@example.com>",
            "raw_mime_b64": base64.b64encode(b"Subject: Test\r\n\r\nHi").decode("ascii"),
        }
    ).encode("utf-8")

    wrong_sig = hmac.new(
        b"wrong-unrelated-secret", f"{now_ts}.".encode() + email_body, hashlib.sha256
    ).hexdigest()
    cf_bad = portal.post(
        "/api/v1/webhooks/cloudflare-email",
        content=email_body,
        headers={
            "X-ShareHouse-Timestamp": now_ts,
            "X-ShareHouse-Signature": f"sha256={wrong_sig}",
            "Content-Type": "application/json",
        },
    )
    assert cf_bad.status_code == 401

    good_sig = hmac.new(
        cf_secret.encode("utf-8"), f"{now_ts}.".encode() + email_body, hashlib.sha256
    ).hexdigest()
    cf_ok = portal.post(
        "/api/v1/webhooks/cloudflare-email",
        content=email_body,
        headers={
            "X-ShareHouse-Timestamp": now_ts,
            "X-ShareHouse-Signature": f"sha256={good_sig}",
            "Content-Type": "application/json",
        },
    )
    assert cf_ok.status_code == 200
