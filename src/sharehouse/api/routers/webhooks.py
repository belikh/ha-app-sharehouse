"""External listener (:8098) fail-closed HMAC webhooks & Bearer mobile-push ingestion."""

from __future__ import annotations

import base64
import contextlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_caller_identity,
    get_db_conn,
    get_runtime_options,
    get_service_registry,
    get_vault,
    read_upload_bytes_capped,
)
from sharehouse.banking.bus import fetch_event_by_id, ingest_bank_events
from sharehouse.banking.cdr_bridges import BankSyncAdapter, RedbarkAdapter
from sharehouse.banking.mobile_push import (
    UnapprovedPushPackageError,
    normalize_mobile_push_payload,
)
from sharehouse.banking.up_api import UpBankAdapter
from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.schemas.banking import BankTransactionEvent
from sharehouse.schemas.common import UtcDateTimeStr
from sharehouse.security.audit import AuditLogger
from sharehouse.security.auth_portal import (
    verify_cloudflare_webhook_hmac,
    verify_redbark_webhook_hmac,
    verify_standard_webhook_hmac,
    verify_up_webhook_hmac,
)
from sharehouse.security.rbac import CallerIdentity
from sharehouse.security.vault import SecretVault, VaultLockedError, VaultNotFoundError

router = APIRouter(tags=["Webhooks"])


class WebhookAckResponse(BaseModel):
    accepted: Literal[True] = True
    event_id: str | None = None
    duplicate: bool = False


class MobilePushIngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_adapter: Literal["android_notification", "ios_shortcut"]
    package: str
    title: str
    text: str
    timestamp: UtcDateTimeStr
    device_id: str | None = None
    account_id: str


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _audit_webhook_auth_failure(
    audit: AuditLogger,
    conn: sqlite3.Connection,
    *,
    action: str,
    entity_id: str,
    detail: str,
) -> None:
    with contextlib.suppress(VaultLockedError):
        audit.log_event(
            conn,
            actor_ha_user_id=None,
            actor_resident_id=None,
            actor_display_name="webhook",
            auth_channel="webhook",
            action=action,
            entity_type="webhook",
            entity_id=entity_id,
            diff={"reason": detail},
        )


def _resolve_connection_webhook_secret(
    conn: sqlite3.Connection,
    vault: SecretVault,
    *,
    source_adapter: str,
    connection_id: str | None = None,
) -> tuple[str, str]:
    """Return (bank_connection_id, webhook_secret_plaintext) or raise ApiError(401)."""
    bank_conn_id, secret, _ = _resolve_connection_secrets(
        conn, vault, source_adapter=source_adapter, connection_id=connection_id
    )
    return bank_conn_id, secret


def _resolve_connection_secrets(
    conn: sqlite3.Connection,
    vault: SecretVault,
    *,
    source_adapter: str,
    connection_id: str | None = None,
) -> tuple[str, str, str | None]:
    """Return (bank_connection_id, webhook_secret_plaintext, pat_token_or_none)."""
    if connection_id is not None:
        row = conn.execute(
            """
            SELECT id, webhook_vault_secret_id, vault_secret_id
            FROM bank_connections
            WHERE id = ? AND source_adapter = ? AND status != 'DISCONNECTED';
            """,
            (connection_id, source_adapter),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT id, webhook_vault_secret_id, vault_secret_id
            FROM bank_connections
            WHERE source_adapter = ? AND status != 'DISCONNECTED'
            ORDER BY created_at ASC LIMIT 1;
            """,
            (source_adapter,),
        ).fetchone()

    if row is None or not row["webhook_vault_secret_id"]:
        raise ApiError(
            401,
            "invalid_webhook_signature",
            f"No active {source_adapter} webhook secret configured",
        )
    try:
        secret = vault.get_secret_plaintext(str(row["webhook_vault_secret_id"]))
    except VaultNotFoundError as exc:
        raise ApiError(401, "invalid_webhook_signature", "Webhook secret missing in vault") from exc

    pat_token: str | None = None
    if row["vault_secret_id"]:
        with contextlib.suppress(VaultNotFoundError, VaultLockedError):
            pat_token = vault.get_secret_plaintext(str(row["vault_secret_id"]))

    return str(row["id"]), secret, pat_token


def _record_webhook_delivery_if_new(
    conn: sqlite3.Connection,
    *,
    bank_connection_id: str,
    provider_event_id: str,
    event_type: str,
) -> bool:
    """Insert into webhook_deliveries; return True if new, False if duplicate."""
    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    exp_iso = (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    existing = conn.execute(
        """
        SELECT id FROM webhook_deliveries
        WHERE bank_connection_id = ? AND provider_event_id = ?;
        """,
        (bank_connection_id, provider_event_id),
    ).fetchone()
    if existing is not None:
        return False
    conn.execute(
        """
        INSERT INTO webhook_deliveries (
            bank_connection_id, provider_event_id, event_type, received_at, expires_at
        ) VALUES (?, ?, ?, ?, ?);
        """,
        (bank_connection_id, provider_event_id, event_type, now_iso, exp_iso),
    )
    return True


@router.post("/api/v1/webhooks/up-bank", response_model=WebhookAckResponse)
async def receive_up_bank_webhook(
    request: Request,
    connection_id: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db_conn),
    vault: SecretVault = Depends(get_vault),
    audit: AuditLogger = Depends(get_audit_logger),
    options: RuntimeOptions = Depends(get_runtime_options),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> WebhookAckResponse:
    raw_body = await read_upload_bytes_capped(request, options.max_upload_mb)
    sig = request.headers.get("x-up-authenticity-signature")

    try:
        bank_conn_id, secret, pat_token = _resolve_connection_secrets(
            conn, vault, source_adapter="up_api", connection_id=connection_id
        )
    except ApiError:
        _audit_webhook_auth_failure(
            audit,
            conn,
            action="webhook.up_signature_failed",
            entity_id=connection_id or "up_api",
            detail="Missing connection or webhook secret",
        )
        raise

    if not verify_up_webhook_hmac(raw_body, sig, secret):
        _audit_webhook_auth_failure(
            audit,
            conn,
            action="webhook.up_signature_failed",
            entity_id=bank_conn_id,
            detail="X-Up-Authenticity-Signature mismatch",
        )
        raise ApiError(401, "invalid_webhook_signature", "Invalid Up Bank webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        data = payload["data"]
        webhook_event_id = str(data["id"])
        event_type = str(data["attributes"]["eventType"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ApiError(400, "invalid_webhook_payload", f"Malformed Up Bank payload: {exc}") from exc

    acct_row = conn.execute(
        "SELECT id FROM bank_accounts WHERE bank_connection_id = ? LIMIT 1;",
        (bank_conn_id,),
    ).fetchone()
    internal_acct_id = str(acct_row["id"]) if acct_row is not None else "acct_up_default"

    with begin_immediate(conn):
        is_new = _record_webhook_delivery_if_new(
            conn,
            bank_connection_id=bank_conn_id,
            provider_event_id=webhook_event_id,
            event_type=event_type,
        )
        if not is_new:
            return WebhookAckResponse(accepted=True, event_id=webhook_event_id, duplicate=True)

        now_iso = _utc_now_iso()
        if event_type == "PING":
            conn.execute(
                "UPDATE bank_connections SET last_webhook_ping_at = ?, updated_at = ? WHERE id = ?;",
                (now_iso, now_iso, bank_conn_id),
            )
            return WebhookAckResponse(accepted=True, event_id=webhook_event_id, duplicate=False)

        conn.execute(
            "UPDATE bank_connections SET last_sync_at = ?, updated_at = ? WHERE id = ?;",
            (now_iso, now_iso, bank_conn_id),
        )
        injected_client: Any = registry.extra.get("up_http_client") or getattr(
            request.app.state, "up_http_client", None
        )
        injected_transport: Any = registry.extra.get("up_http_transport") or getattr(
            request.app.state, "up_http_transport", None
        )
        if injected_client is not None:
            adapter = UpBankAdapter(
                pat_token=pat_token or "",
                webhook_secret=secret,
                internal_account_id=internal_acct_id,
                http_client=injected_client,
            )
            events = await adapter.parse_webhook(request.headers, raw_body)
        else:
            client_kwargs: dict[str, Any] = {"timeout": 15.0}
            if injected_transport is not None:
                client_kwargs["transport"] = injected_transport
            async with httpx.AsyncClient(**client_kwargs) as up_client:
                adapter = UpBankAdapter(
                    pat_token=pat_token or "",
                    webhook_secret=secret,
                    internal_account_id=internal_acct_id,
                    http_client=up_client,
                )
                events = await adapter.parse_webhook(request.headers, raw_body)
        if events:
            ingest_bank_events(conn, events, registry=registry, audit=audit)

    return WebhookAckResponse(accepted=True, event_id=webhook_event_id, duplicate=False)


@router.post("/api/v1/webhooks/banksync", response_model=WebhookAckResponse)
async def receive_banksync_webhook(
    request: Request,
    connection_id: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db_conn),
    vault: SecretVault = Depends(get_vault),
    audit: AuditLogger = Depends(get_audit_logger),
    options: RuntimeOptions = Depends(get_runtime_options),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> WebhookAckResponse:
    raw_body = await read_upload_bytes_capped(request, options.max_upload_mb)
    wh_id = request.headers.get("webhook-id")
    wh_ts = request.headers.get("webhook-timestamp")
    wh_sig = request.headers.get("webhook-signature")

    try:
        bank_conn_id, secret = _resolve_connection_webhook_secret(
            conn, vault, source_adapter="banksync", connection_id=connection_id
        )
    except ApiError:
        _audit_webhook_auth_failure(
            audit,
            conn,
            action="webhook.banksync_signature_failed",
            entity_id=connection_id or "banksync",
            detail="Missing connection or webhook secret",
        )
        raise

    if not verify_standard_webhook_hmac(
        raw_body,
        webhook_id=wh_id,
        webhook_timestamp=wh_ts,
        webhook_signature=wh_sig,
        secret=secret,
    ):
        _audit_webhook_auth_failure(
            audit,
            conn,
            action="webhook.banksync_signature_failed",
            entity_id=bank_conn_id,
            detail="BankSync Standard Webhooks signature/timestamp invalid",
        )
        raise ApiError(401, "invalid_webhook_signature", "Invalid BankSync webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        evt_type = str(payload["type"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ApiError(
            400, "invalid_webhook_payload", f"Malformed BankSync payload: {exc}"
        ) from exc

    acct_row = conn.execute(
        "SELECT id FROM bank_accounts WHERE bank_connection_id = ? LIMIT 1;",
        (bank_conn_id,),
    ).fetchone()
    internal_acct_id = str(acct_row["id"]) if acct_row is not None else "acct_banksync_default"

    assert wh_id is not None
    with begin_immediate(conn):
        is_new = _record_webhook_delivery_if_new(
            conn,
            bank_connection_id=bank_conn_id,
            provider_event_id=wh_id,
            event_type=evt_type,
        )
        if not is_new:
            return WebhookAckResponse(accepted=True, event_id=wh_id, duplicate=True)

        now_iso = _utc_now_iso()
        conn.execute(
            "UPDATE bank_connections SET last_sync_at = ?, updated_at = ? WHERE id = ?;",
            (now_iso, now_iso, bank_conn_id),
        )
        adapter = BankSyncAdapter(
            api_key="",
            webhook_secret=secret,
            internal_account_id=internal_acct_id,
        )
        events = await adapter.parse_webhook(request.headers, raw_body)
        if events:
            ingest_bank_events(conn, events, registry=registry, audit=audit)

    return WebhookAckResponse(accepted=True, event_id=wh_id, duplicate=False)


@router.post("/api/v1/webhooks/redbark", response_model=WebhookAckResponse)
async def receive_redbark_webhook(
    request: Request,
    connection_id: str | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db_conn),
    vault: SecretVault = Depends(get_vault),
    audit: AuditLogger = Depends(get_audit_logger),
    options: RuntimeOptions = Depends(get_runtime_options),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> WebhookAckResponse:
    raw_body = await read_upload_bytes_capped(request, options.max_upload_mb)
    sig = request.headers.get("x-redbark-signature")

    try:
        bank_conn_id, secret = _resolve_connection_webhook_secret(
            conn, vault, source_adapter="redbark", connection_id=connection_id
        )
    except ApiError:
        _audit_webhook_auth_failure(
            audit,
            conn,
            action="webhook.redbark_signature_failed",
            entity_id=connection_id or "redbark",
            detail="Missing connection or webhook secret",
        )
        raise

    if not verify_redbark_webhook_hmac(raw_body, sig, secret):
        _audit_webhook_auth_failure(
            audit,
            conn,
            action="webhook.redbark_signature_failed",
            entity_id=bank_conn_id,
            detail="X-Redbark-Signature mismatch",
        )
        raise ApiError(401, "invalid_webhook_signature", "Invalid Redbark webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        evt_type = str(payload["event"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ApiError(400, "invalid_webhook_payload", f"Malformed Redbark payload: {exc}") from exc

    acct_row = conn.execute(
        "SELECT id FROM bank_accounts WHERE bank_connection_id = ? LIMIT 1;",
        (bank_conn_id,),
    ).fetchone()
    internal_acct_id = str(acct_row["id"]) if acct_row is not None else "acct_redbark_default"

    with begin_immediate(conn):
        adapter = RedbarkAdapter(
            api_key="",
            webhook_secret=secret,
            internal_account_id=internal_acct_id,
        )
        events = await adapter.parse_webhook(request.headers, raw_body)
        if events:
            ingest_bank_events(conn, events, registry=registry, audit=audit)
        now_iso = _utc_now_iso()
        conn.execute(
            "UPDATE bank_connections SET last_sync_at = ?, updated_at = ? WHERE id = ?;",
            (now_iso, now_iso, bank_conn_id),
        )

    return WebhookAckResponse(accepted=True, event_id=evt_type, duplicate=False)


@router.post("/api/v1/webhooks/cloudflare-email", response_model=WebhookAckResponse)
async def receive_cloudflare_email_webhook(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db_conn),
    vault: SecretVault = Depends(get_vault),
    audit: AuditLogger = Depends(get_audit_logger),
    options: RuntimeOptions = Depends(get_runtime_options),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> WebhookAckResponse:
    raw_body = await read_upload_bytes_capped(request, options.max_upload_mb)
    sig = request.headers.get("x-sharehouse-signature")
    ts = request.headers.get("x-sharehouse-timestamp")

    secret: str | None = None
    try:
        metas = vault.list_metadata("webhook_hmac")
        matched_id: str | None = None
        for meta in metas:
            if meta.id == "sys_cloudflare_webhook_hmac":
                matched_id = meta.id
                break
        if matched_id is None:
            for meta in metas:
                if "cloudflare" in meta.id.lower() or "cloudflare" in meta.label.lower():
                    matched_id = meta.id
                    break
        if matched_id is not None:
            secret = vault.get_secret_plaintext(matched_id)
    except (VaultLockedError, VaultNotFoundError):
        secret = None

    if not secret or not verify_cloudflare_webhook_hmac(
        raw_body, signature_header=sig, timestamp_header=ts, secret=secret
    ):
        _audit_webhook_auth_failure(
            audit,
            conn,
            action="webhook.cloudflare_signature_failed",
            entity_id="cloudflare_email",
            detail="X-ShareHouse-Signature or timestamp invalid",
        )
        raise ApiError(401, "invalid_webhook_signature", "Invalid Cloudflare webhook signature")

    content_type = request.headers.get("content-type", "").lower()
    message_id: str | None = None
    raw_mime: bytes

    if "application/json" in content_type:
        try:
            body_json = json.loads(raw_body.decode("utf-8"))
            message_id = str(body_json["message_id"])
            raw_mime = base64.b64decode(str(body_json["raw_mime_b64"]))
        except Exception as exc:
            raise ApiError(
                400, "invalid_email_payload", f"Malformed JSON email payload: {exc}"
            ) from exc
    else:
        raw_mime = raw_body
        # Extract Message-ID header if present
        for line in raw_body.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                break
            if line.lower().startswith("message-id:"):
                message_id = line.split(":", 1)[1].strip()
                break

    if message_id:
        dup = conn.execute(
            "SELECT id FROM ingested_emails WHERE rfc5322_message_id = ? LIMIT 1;",
            (message_id,),
        ).fetchone()
        if dup is not None:
            return WebhookAckResponse(accepted=True, event_id=str(dup["id"]), duplicate=True)

    if registry.ingestion is not None:
        acct_row = conn.execute(
            "SELECT id FROM email_accounts WHERE channel_type = 'cloudflare_webhook' LIMIT 1;"
        ).fetchone()
        res = await registry.ingestion.ingest_raw_email(
            conn,
            str(acct_row["id"]) if acct_row else None,
            "INBOX",
            0,
            0,
            raw_mime,
        )
        return WebhookAckResponse(
            accepted=True,
            event_id=str(res.get("ingested_email_id") or message_id or ""),
            duplicate=bool(res.get("duplicate", False)),
        )

    return WebhookAckResponse(accepted=True, event_id=message_id, duplicate=False)


@router.post(
    "/api/v1/banking/mobile-push",
    response_model=BankTransactionEvent,
    status_code=202,
)
def ingest_mobile_bank_push(
    body: MobilePushIngestRequest,
    identity: CallerIdentity = Depends(get_caller_identity),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
    audit: AuditLogger = Depends(get_audit_logger),
) -> BankTransactionEvent:
    if identity.token_scope != "mobile_push":
        raise ApiError(
            403,
            "token_scope_forbidden",
            "Endpoint requires a mobile_push Bearer token",
        )

    acct = conn.execute("SELECT id FROM bank_accounts WHERE id = ?;", (body.account_id,)).fetchone()
    if acct is None:
        raise ApiError(404, "account_not_found", f"BankAccount {body.account_id!r} not found")

    try:
        ev_dict = normalize_mobile_push_payload(
            source_adapter=body.source_adapter,
            package=body.package,
            title=body.title,
            text=body.text,
            timestamp_utc=body.timestamp,
            account_id=body.account_id,
            device_id=body.device_id,
        )
    except UnapprovedPushPackageError as exc:
        raise ApiError(422, "unapproved_banking_app_package", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(422, "invalid_mobile_push_payload", str(exc)) from exc

    with begin_immediate(conn):
        res = ingest_bank_events(
            conn,
            [ev_dict],
            registry=registry,
            audit=audit,
            auto_reconcile=False,
        )
        if res["imported_event_ids"]:
            stored = fetch_event_by_id(conn, str(res["imported_event_ids"][0]))
            if stored is not None:
                return stored

    # Duplicate hash case: return existing event
    existing = conn.execute(
        "SELECT * FROM bank_transactions WHERE dedup_hash = ?;", (ev_dict["dedup_hash"],)
    ).fetchone()
    if existing is not None:
        from sharehouse.banking.quarantine import row_to_bank_event

        return row_to_bank_event(existing)
    return BankTransactionEvent.model_validate(ev_dict)
