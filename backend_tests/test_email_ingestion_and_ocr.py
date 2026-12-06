"""Tests for multi-channel email ingestion, anti-spoofing, PDF/QR/OCR, and M3 routers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import time
import uuid
from email.message import EmailMessage
from typing import Any

import httpx
import pikepdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from reportlab.pdfgen import canvas

from sharehouse.db.engine import begin_immediate
from sharehouse.ingestion.anti_spoof import build_bank_alert_event, verify_bank_alert_authenticity
from sharehouse.ingestion.cloudflare_email import (
    CLOUDFLARE_MAX_MIME_BYTES,
    CloudflareWebhookError,
    verify_cloudflare_webhook_signature,
)
from sharehouse.ingestion.gmail_api import (
    GmailAuthRevokedError,
    decode_base64url,
    exchange_or_refresh_gmail_token,
    sync_gmail_history,
)
from sharehouse.ingestion.imap_client import ImapClientSession, sync_imap_mailbox
from sharehouse.ingestion.ms_graph import (
    poll_device_code_token,
    start_device_code_flow,
    sync_ms_graph_delta,
)
from sharehouse.ingestion.ocr_worker import run_serialized_ocr
from sharehouse.ingestion.pdf_extractor import (
    extract_pdf_native,
    unlock_pdf_in_memory,
    unwrap_email_message,
)
from sharehouse.ingestion.qr_decoder import (
    parse_epc_qr_payload,
    parse_swiss_qr_bill_payload,
    verify_iban_mod97,
    verify_swiss_qrr_mod10,
)
from sharehouse.ingestion.retention import purge_expired_attachments
from sharehouse.ingestion.triage import (
    classify_email_message,
    compute_message_dedup_key,
    detect_magic_mime,
    extract_plus_category_hint,
)

INGRESS_HEADERS = {
    "X-Remote-User-Id": "ha-owner-1",
    "X-Ingress-Path": "/api/hassio_ingress/test_token_12345678",
}


def _bootstrap_admin(ingress_client: TestClient) -> str:
    resp = ingress_client.post(
        "/api/v1/auth/bootstrap",
        headers=INGRESS_HEADERS,
        json={
            "house_name": "42 Maple ShareHouse",
            "default_currency": "AUD",
            "timezone": "Australia/Sydney",
            "vacancy_policy": "absorb_by_active",
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["resident_id"])


def _make_pdf_bytes(text_lines: list[str], *, password: str | None = None) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    y = 760
    for line in text_lines:
        c.drawString(50, y, line)
        y -= 18
    c.showPage()
    c.save()
    raw = buf.getvalue()
    if password is None:
        return raw
    enc_buf = io.BytesIO()
    with pikepdf.open(io.BytesIO(raw)) as pdf:
        pdf.save(
            enc_buf,
            encryption=pikepdf.Encryption(owner=password, user=password, R=6),
        )
    return enc_buf.getvalue()


def _make_raw_email(
    *,
    from_addr: str = "billing@originenergy.com.au",
    to_addr: str = "42maple.bills+elec@gmail.com",
    subject: str = "Your Origin Energy Tax Invoice",
    message_id: str | None = "<msg-1@originenergy.com.au>",
    body: str = "Tax Invoice attached.",
    extra_headers: list[tuple[str, str]] | None = None,
    attachment: tuple[str, str, bytes] | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    if message_id:
        msg["Message-ID"] = message_id
    for k, v in extra_headers or []:
        msg[k] = v
    msg.set_content(body)
    if attachment is not None:
        fname, ctype, data = attachment
        maintype, subtype = ctype.split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=fname)
    return msg.as_bytes()


class _FakeImapSession(ImapClientSession):
    def __init__(self, uidvalidity: int, messages: dict[int, bytes]) -> None:
        super().__init__("imap.example.com", 993)
        self.uidvalidity = uidvalidity
        self.messages = messages
        self.fetched_uids: list[int] = []

    def select_mailbox(self, mailbox: str, *, readonly: bool = True) -> int:
        return self.uidvalidity

    def uid_search(self, criteria: str) -> list[int]:
        if criteria.startswith("UID "):
            start = int(criteria.split()[1].split(":")[0])
            uids = sorted(self.messages.keys())
            # Simulate RFC 3501 N:* quirk returning highest UID when all < start
            res = [u for u in uids if u >= start]
            if not res and uids:
                return [uids[-1]]
            return res
        return sorted(self.messages.keys())

    def uid_fetch_headers(self, uids: list[int]) -> list[Any]:
        from email import message_from_bytes

        from sharehouse.ingestion.imap_client import HeaderMeta

        out = []
        for u in uids:
            raw = self.messages[u]
            m = message_from_bytes(raw)
            out.append(
                HeaderMeta(
                    uid=u,
                    message_id=m.get("Message-ID"),
                    internaldate="01-Apr-2026 10:00:00 +1000",
                    from_hdr=str(m.get("From") or ""),
                    subject=str(m.get("Subject") or ""),
                    rfc822_size=len(raw),
                )
            )
        return out

    def uid_fetch_rfc822_peek(self, uid: int) -> bytes:
        self.fetched_uids.append(uid)
        return self.messages[uid]


async def test_imap_uidvalidity_watermark_and_dedup(runtime_bundle: dict[str, Any]) -> None:
    registry = runtime_bundle["registry"]
    now = "2026-04-01T00:00:00Z"
    with registry.db.raw_connection() as conn:
        with begin_immediate(conn):
            conn.execute(
                "INSERT INTO house_settings (house_id, house_name, created_at, updated_at) VALUES ('default', 'House', ?, ?);",
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO email_accounts (
                    id, house_id, label, channel_type, email_address, imap_host, created_at, updated_at
                ) VALUES ('acc_1', 'default', 'Bills', 'imap_app_password', 'bills@house.tld', 'imap.gmail.com', ?, ?);
                """,
                (now, now),
            )

        eml1 = _make_raw_email(message_id="<m1@origin.au>")
        eml2 = _make_raw_email(message_id="<m2@origin.au>")
        eml3 = _make_raw_email(message_id="<m3@origin.au>")

        seen_hashes: set[str] = set()

        async def _ingest(mb: str, uv: int, uid: int, raw: bytes) -> dict[str, Any]:
            from email import message_from_bytes

            msg = message_from_bytes(raw)
            dh = compute_message_dedup_key(mb, msg.get("Message-ID"))
            seen_hashes.add(dh)
            with begin_immediate(conn):
                conn.execute(
                    """
                    INSERT INTO ingested_emails (
                        id, email_account_id, mailbox, imap_uidvalidity, imap_uid,
                        message_dedup_hash, received_at, triage_class, processed_at
                    ) VALUES (?, 'acc_1', ?, ?, ?, ?, ?, 'IGNORE_NON_BILL', ?);
                    """,
                    (f"eml_{uuid.uuid4().hex}", mb, uv, uid, dh, now, now),
                )
            return {"bill_created": True}

        # Sync 1: UIDVALIDITY=100, UIDs 1, 2
        c1 = _FakeImapSession(100, {1: eml1, 2: eml2})
        r1 = await sync_imap_mailbox(
            conn, email_account_id="acc_1", mailbox="INBOX", client=c1, ingest_callback=_ingest
        )
        assert r1["messages_fetched"] == 2
        assert c1.fetched_uids == [1, 2]

        # Sync 2: Same UIDVALIDITY=100, no new UIDs (N:* returns [2] quirk -> 0 fetched)
        c2 = _FakeImapSession(100, {1: eml1, 2: eml2})
        r2 = await sync_imap_mailbox(
            conn, email_account_id="acc_1", mailbox="INBOX", client=c2, ingest_callback=_ingest
        )
        assert r2["messages_fetched"] == 0
        assert c2.fetched_uids == []

        # Sync 3: UIDVALIDITY changed to 200; UIDs 1,2 have existing Message-IDs, UID 3 is new
        c3 = _FakeImapSession(200, {1: eml1, 2: eml2, 3: eml3})
        r3 = await sync_imap_mailbox(
            conn,
            email_account_id="acc_1",
            mailbox="INBOX",
            client=c3,
            ingest_callback=_ingest,
            audit=registry.audit,
        )
        assert r3["messages_fetched"] == 1
        assert c3.fetched_uids == [3]

        wm = conn.execute(
            "SELECT uidvalidity, last_uid FROM imap_watermarks WHERE email_account_id='acc_1' AND mailbox='INBOX';"
        ).fetchone()
        assert int(wm["uidvalidity"]) == 200
        assert int(wm["last_uid"]) == 3

        audit_row = conn.execute(
            "SELECT action FROM audit_events WHERE action='IMAP_UIDVALIDITY_CHANGED';"
        ).fetchone()
        assert audit_row is not None


async def test_ms_graph_device_code_and_410_resync(runtime_bundle: dict[str, Any]) -> None:
    registry = runtime_bundle["registry"]
    now = "2026-04-01T00:00:00Z"
    poll_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_calls
        url = str(request.url)
        if url.endswith("/devicecode"):
            return httpx.Response(
                200,
                json={
                    "device_code": "dev_123",
                    "user_code": "ABCD-1234",
                    "verification_uri": "https://microsoft.com/devicelogin",
                    "expires_in": 900,
                    "interval": 5,
                },
            )
        if url.endswith("/token"):
            poll_calls += 1
            if poll_calls == 1:
                return httpx.Response(400, json={"error": "authorization_pending"})
            return httpx.Response(
                200,
                json={"access_token": "tok_access", "refresh_token": "tok_refresh_90d"},
            )
        if "messages/delta" in url:
            if "stale_cursor" in url:
                return httpx.Response(410, json={"error": {"code": "syncStateNotFound"}})
            return httpx.Response(
                200,
                json={
                    "value": [{"id": "msg_1"}],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/mailFolders/Inbox/messages/delta?deltatoken=fresh",
                },
            )
        if url.endswith("/me/messages/msg_1/$value"):
            return httpx.Response(200, content=_make_raw_email())
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        challenge = await start_device_code_flow(client_id="cid-1", http_client=client)
        assert challenge.user_code == "ABCD-1234"

        pending = await poll_device_code_token(
            client_id="cid-1",
            device_code=challenge.device_code,
            vault=registry.vault,
            account_id="acc_ms",
            http_client=client,
        )
        assert pending["status"] == "authorization_pending"

        authorized = await poll_device_code_token(
            client_id="cid-1",
            device_code=challenge.device_code,
            vault=registry.vault,
            account_id="acc_ms",
            http_client=client,
        )
        assert authorized["status"] == "authorized"
        assert (
            registry.vault.get_secret_plaintext(authorized["vault_secret_id"]) == "tok_refresh_90d"
        )

        with registry.db.raw_connection() as conn:
            with begin_immediate(conn):
                conn.execute(
                    "INSERT INTO house_settings (house_id, house_name, created_at, updated_at) VALUES ('default', 'House', ?, ?);",
                    (now, now),
                )
                conn.execute(
                    "INSERT INTO email_accounts (id, house_id, label, channel_type, email_address, created_at, updated_at) VALUES ('acc_ms', 'default', 'Outlook', 'ms_graph_device_code', 'house@outlook.com', ?, ?);",
                    (now, now),
                )
                conn.execute(
                    "INSERT INTO imap_watermarks (email_account_id, mailbox, uidvalidity, last_uid, graph_delta_link, last_synced_at) VALUES ('acc_ms', 'Inbox', 0, 0, 'https://graph.microsoft.com/v1.0/me/mailFolders/Inbox/messages/delta?stale_cursor=1', ?);",
                    (now,),
                )

            async def _ingest_cb(_mb: str, _raw: bytes) -> dict[str, Any]:
                return {"bill_created": True}

            res = await sync_ms_graph_delta(
                conn,
                email_account_id="acc_ms",
                folder_id="Inbox",
                access_token="tok_access",
                ingest_raw_mime_fn=_ingest_cb,
                http_client=client,
            )
            assert res["messages_fetched"] == 1
            row = conn.execute(
                "SELECT graph_delta_link FROM imap_watermarks WHERE email_account_id='acc_ms';"
            ).fetchone()
            assert "deltatoken=fresh" in str(row["graph_delta_link"])


async def test_cloudflare_hmac_and_gmail_guardrails(runtime_bundle: dict[str, Any]) -> None:
    secret = "cf-secret-key"
    body = b"From: billing@originenergy.com.au\r\n\r\nInvoice"
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()

    verify_cloudflare_webhook_signature(
        raw_body=body,
        signature_header=sig,
        timestamp_header=str(ts),
        secret=secret,
        now_epoch=ts,
    )

    with pytest.raises(CloudflareWebhookError) as exc_bad:
        verify_cloudflare_webhook_signature(
            raw_body=body,
            signature_header="deadbeef",
            timestamp_header=str(ts),
            secret=secret,
            now_epoch=ts,
        )
    assert exc_bad.value.status_code == 401

    with pytest.raises(CloudflareWebhookError) as exc_old:
        verify_cloudflare_webhook_signature(
            raw_body=body,
            signature_header=sig,
            timestamp_header=str(ts - 301),
            secret=secret,
            now_epoch=ts,
        )
    assert exc_old.value.status_code == 401

    with pytest.raises(CloudflareWebhookError) as exc_big:
        verify_cloudflare_webhook_signature(
            raw_body=b"x" * (CLOUDFLARE_MAX_MIME_BYTES + 1),
            signature_header=sig,
            timestamp_header=str(ts),
            secret=secret,
            now_epoch=ts,
        )
    assert exc_big.value.status_code == 413

    # Gmail 7-day Testing guardrail + 404 history resync + base64url
    registry = runtime_bundle["registry"]
    now = "2026-04-01T00:00:00Z"
    raw_eml = _make_raw_email()
    b64_eml = base64.urlsafe_b64encode(raw_eml).decode("ascii").rstrip("=")
    assert decode_base64url(b64_eml) == raw_eml

    def _gmail_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://oauth2.googleapis.com/token":
            body_str = request.content.decode()
            if "revoked" in body_str:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.test",
                    "refresh_token": "1//refresh",
                    "refresh_token_expires_in": 604800,
                },
            )
        if "/users/me/history" in url:
            return httpx.Response(404, json={"error": {"code": 404}})
        if "/users/me/messages?" in url or url.endswith("/users/me/messages"):
            return httpx.Response(200, json={"messages": [{"id": "gm_1"}]})
        if "/users/me/messages/gm_1" in url:
            return httpx.Response(200, json={"id": "gm_1", "historyId": "9999", "raw": b64_eml})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_gmail_handler)) as client:
        with registry.db.raw_connection() as conn:
            with begin_immediate(conn):
                conn.execute(
                    "INSERT INTO house_settings (house_id, house_name, created_at, updated_at) VALUES ('default', 'House', ?, ?);",
                    (now, now),
                )
                conn.execute(
                    "INSERT INTO email_accounts (id, house_id, label, channel_type, email_address, created_at, updated_at) VALUES ('acc_gm', 'default', 'Gmail', 'byo_gcp_gmail', 'bills@gmail.com', ?, ?);",
                    (now, now),
                )

            status = await exchange_or_refresh_gmail_token(
                conn,
                email_account_id="acc_gm",
                client_id="cid",
                client_secret="csec",
                refresh_token="1//valid",
                http_client=client,
            )
            assert status.testing_mode_warning is True
            acc_row = conn.execute(
                "SELECT status FROM email_accounts WHERE id='acc_gm';"
            ).fetchone()
            assert acc_row["status"] == "TOKEN_EXPIRING"

            res = await sync_gmail_history(
                conn,
                email_account_id="acc_gm",
                access_token=status.access_token,
                start_history_id="100",
                label_id="Bills",
                ingest_raw_mime_fn=lambda _mb, _raw: _async_const({"bill_created": True}),
                http_client=client,
            )
            assert res["messages_fetched"] == 1
            assert res["history_id"] == "9999"

            with pytest.raises(GmailAuthRevokedError):
                await exchange_or_refresh_gmail_token(
                    conn,
                    email_account_id="acc_gm",
                    client_id="cid",
                    client_secret="csec",
                    refresh_token="revoked",
                    http_client=client,
                )


async def _async_const(val: dict[str, Any]) -> dict[str, Any]:
    return val


def test_triage_and_bank_alert_anti_spoofing() -> None:
    # List-Unsubscribe whitelist override
    vendor_msg = EmailMessage()
    vendor_msg["From"] = "Origin Energy <billing@originenergy.com.au>"
    vendor_msg["To"] = "house+elec@gmail.com"
    vendor_msg["Subject"] = "Your Origin Energy Tax Invoice"
    vendor_msg["List-Unsubscribe"] = "<mailto:unsub@originenergy.com.au>"

    assert extract_plus_category_hint(vendor_msg) == "electricity"
    dec = classify_email_message(
        vendor_msg,
        vendor_domains={"originenergy.com.au"},
        resident_emails={"alice@personal.com"},
        has_pdf_or_image_attachment=True,
    )
    assert dec.triage_class == "UTILITY_BILL"
    assert dec.whitelist_overrode_unsubscribe is True

    # Non-whitelisted marketing with List-Unsubscribe -> IGNORE_NON_BILL
    spam_msg = EmailMessage()
    spam_msg["From"] = "deals@randommarketing.com"
    spam_msg["Subject"] = "Save 20% today"
    spam_msg["List-Unsubscribe"] = "<https://randommarketing.com/unsub>"
    assert (
        classify_email_message(
            spam_msg, vendor_domains={"originenergy.com.au"}, resident_emails=set()
        ).triage_class
        == "IGNORE_NON_BILL"
    )

    # Magic bytes check
    assert detect_magic_mime(b"%PDF-1.7\n...") == "application/pdf"
    assert detect_magic_mime(b"\x89PNG\r\n\x1a\n...") == "image/png"
    assert detect_magic_mime(b"\xff\xd8\xff\xe0...") == "image/jpeg"
    assert detect_magic_mime(b"MZ\x90\x00exe") is None

    # Valid direct Westpac alert with topmost trusted authserv-id
    valid_bank = EmailMessage()
    valid_bank["From"] = "Westpac Alerts <alerts@westpac.com.au>"
    valid_bank["Subject"] = "Westpac Transaction Alert: Payment Received"
    valid_bank["Message-ID"] = "<wp-1@westpac.com.au>"
    valid_bank["Authentication-Results"] = (
        "mx.google.com; dkim=pass header.d=westpac.com.au; "
        "spf=pass smtp.mailfrom=westpac.com.au; "
        "dmarc=pass (p=REJECT) header.from=westpac.com.au"
    )
    valid_bank.set_content("You received $150.00 via Osko. Reference: SH-2026-04-ELEC")

    ev, spoof = build_bank_alert_event(
        valid_bank,
        "You received $150.00 via Osko. Reference: SH-2026-04-ELEC",
        account_id="acct_house",
        account_mode="DEDICATED_HOUSE",
        trusted_authserv_id="mx.google.com",
    )
    assert spoof.verified is True
    assert ev is not None
    assert ev.trust_level == "verified_dkim_email"
    assert ev.status == "PENDING_TENTATIVE"
    assert ev.settled_at is None
    assert ev.visibility_scope == "SHARED_HOUSE"
    assert ev.amount_cents == 15000
    assert ev.osko_reference == "SH-2026-04-ELEC"

    # Spoofed lower Authentication-Results (topmost mx.google.com failed, lower evil header passed)
    spoof_bank = EmailMessage()
    spoof_bank["From"] = "Westpac Alerts <alerts@westpac.com.au>"
    spoof_bank["Subject"] = "Westpac Transaction Alert: Payment Received"
    spoof_bank["Authentication-Results"] = "mx.google.com; spf=fail; dkim=fail; dmarc=fail"
    spoof_bank["Authentication-Results"] = (
        "mx.google.com; spf=pass; dkim=pass header.d=westpac.com.au; dmarc=pass header.from=westpac.com.au"
    )
    res_spoof = verify_bank_alert_authenticity(spoof_bank, trusted_authserv_id="mx.google.com")
    assert res_spoof.verified is False

    # Multiple From: headers rejected (parse raw wire bytes with duplicate From:)
    from email import message_from_bytes

    multi_from = message_from_bytes(
        b"From: alerts@westpac.com.au\r\n"
        b"From: attacker@evil.com\r\n"
        b"Authentication-Results: mx.google.com; spf=pass; dkim=pass header.d=westpac.com.au; dmarc=pass header.from=westpac.com.au\r\n"
        b"\r\nBody"
    )
    assert (
        verify_bank_alert_authenticity(multi_from, trusted_authserv_id="mx.google.com").verified
        is False
    )

    # PayID anti-scam hard reject
    payid_scam = EmailMessage()
    payid_scam["From"] = "PayID <noreply@payid-aus.com.au>"
    payid_scam["Subject"] = "PayID Payment Received: $450.00"
    payid_scam["Authentication-Results"] = (
        "mx.google.com; spf=pass; dkim=pass header.d=payid-aus.com.au; dmarc=pass header.from=payid-aus.com.au"
    )
    res_payid = verify_bank_alert_authenticity(payid_scam, trusted_authserv_id="mx.google.com")
    assert res_payid.verified is False
    assert res_payid.failure_reason == "payid_anti_scam_rejected"


async def test_pdf_unlock_qr_and_serialized_ocr(runtime_bundle: dict[str, Any]) -> None:
    opts = runtime_bundle["options"]
    registry = runtime_bundle["registry"]

    # Encrypted PDF unlock strictly in memory
    enc_pdf = _make_pdf_bytes(
        ["Origin Energy Tax Invoice", "Invoice Number: INV-999111", "Total Amount Due: $125.50"],
        password="2000",
    )
    locked_res = unlock_pdf_in_memory(enc_pdf, ["wrongpass"])
    assert locked_res.unlock_status == "PASSWORD_REQUIRED"
    assert locked_res.unlocked_pdf_bytes is None

    unlocked_res = unlock_pdf_in_memory(enc_pdf, ["wrongpass", "2000"])
    assert unlocked_res.unlock_status == "UNLOCKED_IN_MEMORY"
    assert unlocked_res.unlocked_pdf_bytes is not None

    native = extract_pdf_native(unlocked_res.unlocked_pdf_bytes)
    assert not native.needs_ocr
    assert "INV-999111" in native.full_text

    # HTML sanitizer (zero external fetch) + forwarded-chain unwrap
    eml = EmailMessage()
    eml["From"] = "alice@house.com"
    eml["Subject"] = "Fwd: Your Origin Energy Bill"
    eml.add_alternative(
        "<html><script>evil()</script><img src='https://tracker.evil/pixel.png'/>"
        "<p>---------- Forwarded message ---------<br/>"
        "From: Origin Energy &lt;billing@originenergy.com.au&gt;<br/>"
        "Date: 15 Apr 2026<br/>"
        "Subject: Tax Invoice</p><p>Amount Due:\u00a0$210.00</p></html>",
        subtype="html",
    )
    _, unwrapped = unwrap_email_message(eml.as_bytes())
    assert "evil()" not in unwrapped.text_body
    assert "Amount Due: $210.00" in unwrapped.text_body
    assert unwrapped.subject == "Tax Invoice"
    assert "originenergy.com.au" in (unwrapped.original_from or "")

    # EPC069-12 & Swiss QR-bill checksum tests
    assert verify_iban_mod97("DE89370400440532013000") is True
    assert verify_iban_mod97("DE89370400440532013001") is False

    epc_payload = "\n".join(
        [
            "BCD",
            "002",
            "1",
            "SCT",
            "COBADEFFXXX",
            "Stadtwerke Berlin",
            "DE89370400440532013000",
            "EUR123.45",
            "",
            "RF18539007547034",
            "Electricity Q1",
            "",
        ]
    )
    epc = parse_epc_qr_payload(epc_payload)
    assert epc is not None
    assert epc.amount_cents == 12345
    assert epc.epc_qr_ref == "RF18539007547034"

    # Invalid IBAN checksum rejected
    bad_epc = epc_payload.replace("DE89370400440532013000", "DE89370400440532013001")
    assert parse_epc_qr_payload(bad_epc) is None

    # Swiss QR-bill with valid QR-IBAN (IID 30000) and valid Mod-10 QRR
    # Compute valid 27th digit for 26-digit prefix
    prefix26 = "21000000000313947143000901"
    tbl = (0, 9, 4, 6, 8, 2, 7, 1, 3, 5)
    carry = 0
    for ch in prefix26:
        carry = tbl[(carry + int(ch)) % 10]
    qrr27 = f"{prefix26}{(10 - carry) % 10}"
    assert verify_swiss_qrr_mod10(qrr27) is True
    assert verify_swiss_qrr_mod10(prefix26 + str((int(qrr27[-1]) + 1) % 10)) is False

    swiss_lines = [
        "SPC",
        "0200",
        "1",
        "CH4431999123000889012",
        "S",
        "EWZ Zurich",
        "Tramstrasse",
        "35",
        "8050",
        "Zurich",
        "CH",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
        "0.00",
        "CHF",
        "S",
        "Share House",
        "Maple",
        "42",
        "8000",
        "Zurich",
        "CH",
        "QRR",
        qrr27,
        "Do not use for payment",
        "EPD",
    ]
    swiss = parse_swiss_qr_bill_payload("\n".join(swiss_lines))
    assert swiss is not None
    assert swiss.amount_cents == 0
    assert swiss.is_zero_notification is True
    assert swiss.qrr_ref == qrr27

    # Real Tesseract OCR via Semaphore(1) on rendered text image
    img = Image.new("RGB", (600, 160), color="white")
    draw = ImageDraw.Draw(img)
    draw.text((20, 40), "ORIGIN ENERGY TAX INVOICE TOTAL $145.00", fill="black")
    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")

    assert opts.effective_ocr_dpi(host_ram_mb=2048) == 200
    assert opts.effective_ocr_engine(host_ram_mb=2048) == "tesseract"

    import pytesseract

    available_langs = set(pytesseract.get_languages(config=""))
    tess_lang = (
        "eng" if "eng" in available_langs else ("afr" if "afr" in available_langs else "eng")
    )
    ocr_res = await run_serialized_ocr(
        img_buf.getvalue(),
        is_pdf=False,
        semaphore=registry.ocr_pdf_semaphore,
        options=opts,
        host_ram_mb=2048,
        lang=tess_lang,
    )
    assert ocr_res.engine_used == "tesseract"
    assert ocr_res.dpi_used == 200
    assert ocr_res.pages_processed == 1
    assert os.environ.get("OMP_THREAD_LIMIT") == "1"
    assert "ORIGIN" in ocr_res.text.upper() or "145" in ocr_res.text

    # Verify 3-page initial cap on a 5-page PDF
    multi_buf = io.BytesIO()
    mc = canvas.Canvas(multi_buf)
    for page_idx in range(1, 6):
        mc.drawString(50, 750, f"PAGE {page_idx} ORIGIN ENERGY 145.00")
        mc.showPage()
    mc.save()
    multi_ocr = await run_serialized_ocr(
        multi_buf.getvalue(),
        is_pdf=True,
        semaphore=registry.ocr_pdf_semaphore,
        options=opts,
        host_ram_mb=2048,
        lang=tess_lang,
    )
    assert multi_ocr.total_pages == 5
    assert multi_ocr.pages_processed == 3


def test_email_vendors_and_attachments_routers(runtime_bundle: dict[str, Any]) -> None:
    ingress_app = runtime_bundle["ingress_app"]
    registry = runtime_bundle["registry"]
    client = TestClient(ingress_app, client=("172.30.32.2", 50000))
    admin_id = _bootstrap_admin(client)

    # Create & list email account
    acc_resp = client.post(
        "/api/v1/email/accounts",
        headers=INGRESS_HEADERS,
        json={
            "label": "House Bills IMAP",
            "channel_type": "imap_app_password",
            "email_address": "bills@house.tld",
            "imap_host": "imap.fastmail.com",
            "imap_port": 993,
            "trusted_authserv_id": "fastmail.com",
        },
    )
    assert acc_resp.status_code == 201, acc_resp.text
    acc_id = acc_resp.json()["id"]

    list_resp = client.get("/api/v1/email/accounts", headers=INGRESS_HEADERS)
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1

    # Create vendor & verify auto_approve_enabled gate (>= 1 prior approved bill)
    ven_resp = client.post(
        "/api/v1/vendors",
        headers=INGRESS_HEADERS,
        json={
            "vendor_slug": "origin_au",
            "vendor_name": "Origin Energy",
            "category": "electricity",
            "bpay_biller_code": "12345",
        },
    )
    assert ven_resp.status_code == 201, ven_resp.text
    ven_id = ven_resp.json()["id"]
    assert ven_resp.json()["auto_approve_enabled"] is False

    bad_patch = client.patch(
        f"/api/v1/vendors/{ven_id}",
        headers=INGRESS_HEADERS,
        json={"auto_approve_enabled": True},
    )
    assert bad_patch.status_code == 400

    # Upload attachment (415 invalid magic, 413 oversize, 201 valid PDF)
    bad_magic = client.post(
        "/api/v1/attachments",
        headers=INGRESS_HEADERS,
        files={"file": ("evil.pdf", b"MZ-not-a-pdf", "application/pdf")},
    )
    assert bad_magic.status_code == 415

    too_big = client.post(
        "/api/v1/attachments",
        headers=INGRESS_HEADERS,
        files={"file": ("big.pdf", b"%PDF-1.4\n" + b"0" * (6 * 1024 * 1024), "application/pdf")},
    )
    assert too_big.status_code == 413

    pdf_bytes = _make_pdf_bytes(["Attachment PDF"])
    up_ok = client.post(
        "/api/v1/attachments",
        headers=INGRESS_HEADERS,
        files={"file": ("bill.pdf", pdf_bytes, "application/pdf")},
        data={"purpose": "asset_receipt"},
    )
    assert up_ok.status_code == 201, up_ok.text
    att_id = up_ok.json()["id"]

    # Former tenant occupancy-window scoping on attachment download
    now = "2026-04-01T00:00:00Z"
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            "INSERT INTO rooms (id, house_id, name, created_at, updated_at) VALUES ('room_1', 'default', 'Room 1', ?, ?);",
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name, role, is_active, created_at, updated_at
            ) VALUES ('res_former', 'default', 'ha-member-1', 'Bob Former', 'Bob Former', 'former_tenant', 1, ?, ?);
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO occupancies (
                id, house_id, resident_id, room_id, move_in_date, move_out_date, created_at, updated_at
            ) VALUES ('occ_1', 'default', 'res_former', 'room_1', '2026-01-01', '2026-03-31', ?, ?);
            """,
            (now, now),
        )
        # Link attachment to a bill OUTSIDE former tenant window (May 2026)
        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_id, primary_attachment_id, vendor_name, category, currency,
                issue_date, period_start, period_end,
                new_charges_cents, previous_balance_cents, payments_received_cents,
                adjustments_credits_cents, tax_cents, total_amount_due_cents,
                extraction_tier, confidence_score, validation_status, status, created_at, updated_at
            ) VALUES (
                'bill_out', 'default', ?, ?, 'Origin Energy', 'electricity', 'AUD',
                '2026-05-05', '2026-04-15', '2026-05-15',
                10000, 0, 0, 0, 909, 10000, 'template', 1.0, 'PASS', 'NEEDS_REVIEW', ?, ?
            );
            """,
            (ven_id, att_id, now, now),
        )

    former_headers = {
        "X-Remote-User-Id": "ha-member-1",
        "X-Ingress-Path": "/api/hassio_ingress/test_token_12345678",
    }
    denied = client.get(f"/api/v1/attachments/{att_id}", headers=former_headers)
    assert denied.status_code == 403

    # Update bill period to overlap former_tenant occupancy (Feb 2026) -> allowed
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            "UPDATE bills SET period_start='2026-02-01', period_end='2026-02-28' WHERE id='bill_out';"
        )
    allowed = client.get(f"/api/v1/attachments/{att_id}", headers=former_headers)
    assert allowed.status_code == 200
    assert allowed.content == pdf_bytes

    # TTL purge -> 410 Gone
    with registry.db.raw_connection() as conn:
        with begin_immediate(conn):
            conn.execute(
                "UPDATE bill_attachments SET retention_expires_at = '2020-01-01T00:00:00Z' WHERE id = ?;",
                (att_id,),
            )
        purged = purge_expired_attachments(
            conn,
            runtime_bundle["options"].resolved_attachments_dir,
            audit=registry.audit,
        )
        assert purged == 1

    gone = client.get(f"/api/v1/attachments/{att_id}", headers=INGRESS_HEADERS)
    assert gone.status_code == 410

    # Update email account
    upd_acc = client.patch(
        f"/api/v1/email/accounts/{acc_id}",
        headers=INGRESS_HEADERS,
        json={"poll_interval_minutes": 10, "imap_idle_enabled": True},
    )
    assert upd_acc.status_code == 200
    assert upd_acc.json()["poll_interval_minutes"] == 10
    assert upd_acc.json()["imap_idle_enabled"] is True

    # Delete email account cleanly
    del_acc = client.delete(f"/api/v1/email/accounts/{acc_id}", headers=INGRESS_HEADERS)
    assert del_acc.status_code == 204
    assert admin_id is not None


async def test_verified_bank_alert_persists_to_banking_bus(runtime_bundle: dict[str, Any]) -> None:
    registry = runtime_bundle["registry"]
    svc = registry.ingestion
    assert svc is not None
    now = "2026-04-01T00:00:00Z"

    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            "INSERT INTO house_settings (house_id, house_name, created_at, updated_at) VALUES ('default', 'House', ?, ?);",
            (now, now),
        )
        conn.execute(
            "INSERT INTO residents (id, house_id, display_name, full_name, role, created_at, updated_at) VALUES ('res_owner', 'default', 'Alice', 'Alice Owner', 'admin', ?, ?);",
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO bank_connections (
                id, house_id, connection_owner_id, source_adapter, institution_name, label, created_at, updated_at
            ) VALUES ('conn_nab', 'default', 'res_owner', 'email_alert', 'NAB', 'NAB Personal', ?, ?);
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO bank_connections (
                id, house_id, connection_owner_id, source_adapter, institution_name, label, created_at, updated_at
            ) VALUES ('conn_wp', 'default', 'res_owner', 'email_alert', 'Westpac', 'Westpac House', ?, ?);
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO bank_accounts (
                id, bank_connection_id, owner_resident_id, display_name, account_mode,
                account_number_masked, currency, is_active, created_at, updated_at
            ) VALUES ('acct_nab', 'conn_nab', 'res_owner', 'NAB Everyday', 'MIXED_PERSONAL', '9999', 'AUD', 1, ?, ?);
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO bank_accounts (
                id, bank_connection_id, owner_resident_id, display_name, account_mode,
                account_number_masked, currency, is_active, created_at, updated_at
            ) VALUES ('acct_wp', 'conn_wp', 'res_owner', 'Westpac House Choice', 'DEDICATED_HOUSE', '4321', 'AUD', 1, ?, ?);
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO email_accounts (
                id, house_id, label, channel_type, email_address, trusted_authserv_id, created_at, updated_at
            ) VALUES ('eml_acc_wp', 'default', 'Bills', 'imap_app_password', 'bills@house.tld', 'mx.google.com', ?, ?);
            """,
            (now, now),
        )

    msg = EmailMessage()
    msg["From"] = "Westpac Alerts <alerts@westpac.com.au>"
    msg["To"] = "bills@house.tld"
    msg["Subject"] = "Westpac Transaction Alert: Payment Received"
    msg["Message-ID"] = "<wp-persist-1@westpac.com.au>"
    msg["Authentication-Results"] = (
        "mx.google.com; dkim=pass header.d=westpac.com.au; "
        "spf=pass smtp.mailfrom=westpac.com.au; "
        "dmarc=pass (p=REJECT) header.from=westpac.com.au"
    )
    msg.set_content("Account ending 4321 received $200.00 via Osko. Reference: SH-2026-04-RENT")

    with registry.db.raw_connection() as conn:
        res = await svc.ingest_raw_email(conn, "eml_acc_wp", "INBOX", 1, 5, msg.as_bytes())
        assert res["triage_class"] == "BANK_TRANSACTION_ALERT"
        assert res["bank_alert_created"] is True
        tx_row = conn.execute(
            "SELECT account_id, trust_level, status, amount_cents, visibility_scope FROM bank_transactions WHERE external_tx_id = '<wp-persist-1@westpac.com.au>';"
        ).fetchone()
        assert tx_row is not None
        assert tx_row["account_id"] == "acct_wp"
        assert tx_row["trust_level"] == "verified_dkim_email"
        assert tx_row["status"] == "PENDING_TENTATIVE"
        assert int(tx_row["amount_cents"]) == 20000
        assert tx_row["visibility_scope"] == "SHARED_HOUSE"


@pytest.mark.asyncio
async def test_gmail_oauth_pkce_start_and_exchange_flow(runtime_bundle: dict[str, Any]) -> None:
    from urllib.parse import parse_qs, urlparse

    ingress_app = runtime_bundle["ingress_app"]
    registry = runtime_bundle["registry"]
    client = TestClient(ingress_app, client=("172.30.32.2", 50000))
    _bootstrap_admin(client)

    # Non-Gmail account must reject Gmail OAuth start
    imap_acc = client.post(
        "/api/v1/email/accounts",
        headers=INGRESS_HEADERS,
        json={
            "label": "Fastmail IMAP",
            "channel_type": "imap_app_password",
            "email_address": "bills@house.tld",
            "imap_host": "imap.fastmail.com",
        },
    )
    assert imap_acc.status_code == 201
    bad_start = client.post(
        f"/api/v1/email/accounts/{imap_acc.json()['id']}/gmail-oauth/start",
        headers=INGRESS_HEADERS,
        json={"client_id": "cid-1", "client_secret": "csec-1"},
    )
    assert bad_start.status_code == 400

    # Create Gmail OAuth account
    gm_acc = client.post(
        "/api/v1/email/accounts",
        headers=INGRESS_HEADERS,
        json={
            "label": "House Gmail",
            "channel_type": "byo_gcp_gmail",
            "email_address": "42maple.bills@gmail.com",
        },
    )
    assert gm_acc.status_code == 201
    gm_id = gm_acc.json()["id"]

    start_resp = client.post(
        f"/api/v1/email/accounts/{gm_id}/gmail-oauth/start",
        headers=INGRESS_HEADERS,
        json={
            "client_id": "12345.apps.googleusercontent.com",
            "client_secret": "GOCSPX-secret-value",
            "redirect_uri": "http://127.0.0.1",
        },
    )
    assert start_resp.status_code == 200
    started = start_resp.json()
    parsed = urlparse(started["authorization_url"])
    assert parsed.scheme == "https" and parsed.netloc == "accounts.google.com"
    qs = parse_qs(parsed.query)
    assert qs["scope"] == ["https://www.googleapis.com/auth/gmail.readonly"]
    assert qs["access_type"] == ["offline"]
    assert qs["prompt"] == ["consent"]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["login_hint"] == ["42maple.bills@gmail.com"]
    assert qs["state"] == [started["state"]]

    # State mismatch must fail closed with 400
    mismatch = client.post(
        f"/api/v1/email/accounts/{gm_id}/gmail-oauth/exchange",
        headers=INGRESS_HEADERS,
        json={"code_or_redirect_url": "http://127.0.0.1/?state=wrong-state&code=4/0Atest"},
    )
    assert mismatch.status_code == 400
    assert mismatch.json()["error_code"] == "oauth_state_mismatch"

    # Mock Google OAuth token endpoint (first response: Testing mode 7-day expiry; second: Production)
    seen_forms: list[str] = []
    call_idx = 0

    def _oauth_token_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        seen_forms.append(request.content.decode("utf-8"))
        if call_idx == 1:
            return httpx.Response(
                200,
                json={
                    "access_token": "ya29.testing-access",
                    "refresh_token": "1//testing-refresh",
                    "refresh_token_expires_in": 604800,
                    "token_type": "Bearer",
                },
            )
        return httpx.Response(
            200,
            json={
                "access_token": "ya29.prod-access",
                "refresh_token": "1//prod-refresh",
                "token_type": "Bearer",
            },
        )

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(_oauth_token_handler))
    registry.extra["gmail_oauth_http_client"] = mock_http
    try:
        ex1 = client.post(
            f"/api/v1/email/accounts/{gm_id}/gmail-oauth/exchange",
            headers=INGRESS_HEADERS,
            json={
                "code_or_redirect_url": (
                    f"http://127.0.0.1/?state={started['state']}&code=4/0Atest_code_1"
                )
            },
        )
        assert ex1.status_code == 200
        d1 = ex1.json()
        assert d1["testing_mode_warning"] is True
        assert d1["oauth_refresh_expires_at"] is not None
        assert d1["account"]["status"] == "TOKEN_EXPIRING"
        assert "code_verifier=" in seen_forms[0]
        assert "grant_type=authorization_code" in seen_forms[0]

        # Re-authorize without resending client_id/client_secret (reads from vault)
        start2 = client.post(
            f"/api/v1/email/accounts/{gm_id}/gmail-oauth/start",
            headers=INGRESS_HEADERS,
            json={},
        )
        assert start2.status_code == 200
        ex2 = client.post(
            f"/api/v1/email/accounts/{gm_id}/gmail-oauth/exchange",
            headers=INGRESS_HEADERS,
            json={"code_or_redirect_url": "4/0Atest_code_2"},
        )
        assert ex2.status_code == 200
        d2 = ex2.json()
        assert d2["testing_mode_warning"] is False
        assert d2["account"]["status"] == "ACTIVE"
        assert d2["account"]["oauth_refresh_expires_at"] is None
    finally:
        await mock_http.aclose()
        registry.extra.pop("gmail_oauth_http_client", None)

    # Verify encrypted vault stores OAuth JSON under email_oauth
    with registry.db.raw_connection() as conn:
        row = conn.execute(
            "SELECT vault_secret_id FROM email_accounts WHERE id = ?;", (gm_id,)
        ).fetchone()
        assert row is not None and row["vault_secret_id"]
        vault_json = json.loads(registry.vault.get_secret_plaintext(str(row["vault_secret_id"])))
        assert vault_json["client_id"] == "12345.apps.googleusercontent.com"
        assert vault_json["client_secret"] == "GOCSPX-secret-value"
        assert vault_json["refresh_token"] == "1//prod-refresh"
