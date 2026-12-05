"""Email ingestion accounts & MS Graph Device Code Flow router (/api/v1/email/*)."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    get_service_registry,
    get_vault,
    require_admin,
    require_member_or_admin,
)
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.ingestion.ms_graph import (
    MsGraphAuthError,
    MsGraphDeviceCodeExpiredError,
    poll_device_code_token,
    start_device_code_flow,
)
from sharehouse.ingestion.pipeline import IngestionService
from sharehouse.schemas.common import UtcDateTimeStr
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import CallerIdentity
from sharehouse.security.vault import SecretVault, VaultLockedError, VaultNotFoundError

router = APIRouter(tags=["Email"])

EmailChannelType = Literal[
    "imap_app_password",
    "ms_graph_device_code",
    "cloudflare_r2_poll",
    "cloudflare_webhook",
    "byo_gcp_gmail",
]
EmailStatusType = Literal["ACTIVE", "PAUSED", "AUTH_ERROR", "TOKEN_EXPIRING", "DISABLED"]


class EmailAccountDTO(BaseModel):
    id: str
    label: str
    channel_type: EmailChannelType
    email_address: str
    imap_host: str | None = None
    imap_port: int | None = None
    poll_interval_minutes: int
    imap_idle_enabled: bool
    monitored_folders: list[str]
    trusted_authserv_id: str | None = None
    status: EmailStatusType
    last_sync_at: UtcDateTimeStr | None = None
    oauth_refresh_expires_at: UtcDateTimeStr | None = None


class EmailAccountCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=120)
    channel_type: EmailChannelType
    email_address: EmailStr
    imap_host: str | None = None
    imap_port: int | None = Field(default=993, ge=1, le=65535)
    poll_interval_minutes: int = Field(default=5, ge=2, le=60)
    imap_idle_enabled: bool = False
    monitored_folders: list[str] = Field(default_factory=lambda: ["INBOX"])
    trusted_authserv_id: str | None = None
    vault_secret_id: str | None = None


class EmailAccountUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, min_length=1, max_length=120)
    poll_interval_minutes: int | None = Field(default=None, ge=2, le=60)
    imap_idle_enabled: bool | None = None
    monitored_folders: list[str] | None = None
    trusted_authserv_id: str | None = None
    status: Literal["ACTIVE", "PAUSED", "DISABLED"] | None = None


class EmailSyncResult(BaseModel):
    account_id: str
    queued: bool
    messages_fetched: int = Field(ge=0)
    bills_created: int = Field(ge=0)
    bank_alerts_created: int = Field(ge=0)


class DeviceCodeStartResponse(BaseModel):
    user_code: str
    verification_uri: str
    expires_in_seconds: int
    interval_seconds: int


def _row_to_dto(row: sqlite3.Row) -> EmailAccountDTO:
    try:
        folders = json.loads(row["monitored_folders_json"] or '["INBOX"]')
    except ValueError:
        folders = ["INBOX"]
    return EmailAccountDTO(
        id=str(row["id"]),
        label=str(row["label"]),
        channel_type=row["channel_type"],
        email_address=str(row["email_address"]),
        imap_host=row["imap_host"],
        imap_port=int(row["imap_port"]) if row["imap_port"] is not None else None,
        poll_interval_minutes=int(row["poll_interval_minutes"]),
        imap_idle_enabled=bool(int(row["imap_idle_enabled"])),
        monitored_folders=[str(f) for f in folders],
        trusted_authserv_id=row["trusted_authserv_id"],
        status=row["status"],
        last_sync_at=row["last_sync_at"],
        oauth_refresh_expires_at=row["oauth_refresh_expires_at"],
    )


@router.get("/api/v1/email/accounts", response_model=list[EmailAccountDTO])
def list_email_accounts(
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[EmailAccountDTO]:
    rows = conn.execute("SELECT * FROM email_accounts ORDER BY created_at ASC, id ASC;").fetchall()
    return [_row_to_dto(r) for r in rows]


@router.post("/api/v1/email/accounts", response_model=EmailAccountDTO, status_code=201)
def create_email_account(
    body: EmailAccountCreate,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> EmailAccountDTO:
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    acc_id = f"eml_acc_{uuid.uuid4().hex[:16]}"
    folders_json = json.dumps(body.monitored_folders or ["INBOX"])
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO email_accounts (
                id, house_id, label, channel_type, email_address,
                imap_host, imap_port, imap_use_tls, imap_read_only_mode,
                imap_idle_enabled, poll_interval_minutes, trusted_authserv_id,
                monitored_folders_json, vault_secret_id, status, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, 1, 1, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?);
            """,
            (
                acc_id,
                body.label,
                body.channel_type,
                str(body.email_address),
                body.imap_host,
                body.imap_port,
                1 if body.imap_idle_enabled else 0,
                body.poll_interval_minutes,
                body.trusted_authserv_id,
                folders_json,
                body.vault_secret_id,
                now_iso,
                now_iso,
            ),
        )
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="email_account.created",
                entity_type="email_account",
                entity_id=acc_id,
                diff={"channel_type": body.channel_type},
                in_existing_transaction=True,
            )

    row = conn.execute("SELECT * FROM email_accounts WHERE id = ?;", (acc_id,)).fetchone()
    assert row is not None
    return _row_to_dto(row)


@router.patch("/api/v1/email/accounts/{account_id}", response_model=EmailAccountDTO)
def update_email_account(
    account_id: str,
    body: EmailAccountUpdate,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> EmailAccountDTO:
    row = conn.execute("SELECT * FROM email_accounts WHERE id = ?;", (account_id,)).fetchone()
    if row is None:
        raise ApiError(404, "email_account_not_found", f"Email account {account_id!r} not found")

    updates = body.model_dump(exclude_unset=True)
    if not updates:
        return _row_to_dto(row)

    clauses: list[str] = []
    params: list[Any] = []
    if "label" in updates and updates["label"] is not None:
        clauses.append("label = ?")
        params.append(updates["label"])
    if "poll_interval_minutes" in updates and updates["poll_interval_minutes"] is not None:
        clauses.append("poll_interval_minutes = ?")
        params.append(int(updates["poll_interval_minutes"]))
    if "imap_idle_enabled" in updates and updates["imap_idle_enabled"] is not None:
        clauses.append("imap_idle_enabled = ?")
        params.append(1 if updates["imap_idle_enabled"] else 0)
    if "monitored_folders" in updates and updates["monitored_folders"] is not None:
        clauses.append("monitored_folders_json = ?")
        params.append(json.dumps(updates["monitored_folders"]))
    if "trusted_authserv_id" in updates:
        clauses.append("trusted_authserv_id = ?")
        params.append(updates["trusted_authserv_id"])
    if "status" in updates and updates["status"] is not None:
        clauses.append("status = ?")
        params.append(updates["status"])

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    clauses.append("updated_at = ?")
    params.append(now_iso)
    params.append(account_id)

    with begin_immediate(conn):
        conn.execute(
            f"UPDATE email_accounts SET {', '.join(clauses)} WHERE id = ?;",
            tuple(params),
        )
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="email_account.updated",
                entity_type="email_account",
                entity_id=account_id,
                diff=updates,
                in_existing_transaction=True,
            )

    updated = conn.execute("SELECT * FROM email_accounts WHERE id = ?;", (account_id,)).fetchone()
    assert updated is not None
    return _row_to_dto(updated)


@router.delete("/api/v1/email/accounts/{account_id}", status_code=204)
def delete_email_account(
    account_id: str,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    vault: SecretVault = Depends(get_vault),
    audit: AuditLogger = Depends(get_audit_logger),
) -> Response:
    row = conn.execute(
        "SELECT id, vault_secret_id FROM email_accounts WHERE id = ?;", (account_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "email_account_not_found", f"Email account {account_id!r} not found")

    secret_id = row["vault_secret_id"]
    with begin_immediate(conn):
        conn.execute("DELETE FROM email_accounts WHERE id = ?;", (account_id,))
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="email_account.deleted",
                entity_type="email_account",
                entity_id=account_id,
                diff={},
                in_existing_transaction=True,
            )

    if secret_id:
        with contextlib.suppress(VaultNotFoundError, VaultLockedError):
            vault.delete_secret(str(secret_id))

    return Response(status_code=204)


@router.post(
    "/api/v1/email/accounts/{account_id}/sync",
    response_model=EmailSyncResult,
    status_code=202,
)
async def trigger_email_sync(
    account_id: str,
    _identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> EmailSyncResult:
    row = conn.execute("SELECT status FROM email_accounts WHERE id = ?;", (account_id,)).fetchone()
    if row is None:
        raise ApiError(404, "email_account_not_found", f"Email account {account_id!r} not found")
    if row["status"] in {"DISABLED", "PAUSED"}:
        raise ApiError(
            409,
            "email_account_inactive",
            f"Cannot sync email account in status {row['status']}",
        )

    ingestion = registry.ingestion
    if not isinstance(ingestion, IngestionService):
        return EmailSyncResult(
            account_id=account_id,
            queued=True,
            messages_fetched=0,
            bills_created=0,
            bank_alerts_created=0,
        )
    res = await ingestion.sync_email_account(conn, account_id)
    return EmailSyncResult.model_validate(res)


@router.post(
    "/api/v1/email/accounts/{account_id}/device-code/start",
    response_model=DeviceCodeStartResponse,
)
async def start_ms_graph_device_code(
    account_id: str,
    _identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> DeviceCodeStartResponse:
    row = conn.execute(
        "SELECT id, channel_type, imap_host FROM email_accounts WHERE id = ?;",
        (account_id,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "email_account_not_found", f"Email account {account_id!r} not found")
    if row["channel_type"] != "ms_graph_device_code":
        raise ApiError(
            400,
            "invalid_channel_type",
            "Device Code Flow is only supported on ms_graph_device_code accounts",
        )

    client_id = str(row["imap_host"] or registry.extra.get("ms_graph_client_id") or "").strip()
    if not client_id:
        raise ApiError(400, "missing_client_id", "Microsoft Entra client_id not configured")

    challenge = await start_device_code_flow(client_id=client_id)
    pending_map: dict[str, dict[str, str]] = registry.extra.setdefault("ms_graph_device_codes", {})
    pending_map[account_id] = {
        "client_id": client_id,
        "device_code": challenge.device_code,
    }
    return DeviceCodeStartResponse(
        user_code=challenge.user_code,
        verification_uri=challenge.verification_uri,
        expires_in_seconds=challenge.expires_in_seconds,
        interval_seconds=challenge.interval_seconds,
    )


@router.post("/api/v1/email/accounts/{account_id}/device-code/poll", response_model=EmailAccountDTO)
async def poll_ms_graph_device_code(
    account_id: str,
    _identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    vault: SecretVault = Depends(get_vault),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> EmailAccountDTO | JSONResponse:
    row = conn.execute("SELECT * FROM email_accounts WHERE id = ?;", (account_id,)).fetchone()
    if row is None:
        raise ApiError(404, "email_account_not_found", f"Email account {account_id!r} not found")
    if row["channel_type"] != "ms_graph_device_code":
        raise ApiError(
            400,
            "invalid_channel_type",
            "Device Code Flow is only supported on ms_graph_device_code accounts",
        )

    pending_map: dict[str, dict[str, str]] = registry.extra.get("ms_graph_device_codes", {})
    pending = pending_map.get(account_id)
    if not pending:
        raise ApiError(400, "device_code_not_started", "No active device code flow for account")

    try:
        res = await poll_device_code_token(
            client_id=pending["client_id"],
            device_code=pending["device_code"],
            vault=vault,
            account_id=account_id,
        )
    except MsGraphDeviceCodeExpiredError as exc:
        pending_map.pop(account_id, None)
        raise ApiError(410, "device_code_expired", str(exc)) from exc
    except MsGraphAuthError as exc:
        raise ApiError(400, "device_code_auth_failed", str(exc)) from exc

    if res.get("status") == "authorization_pending":
        return JSONResponse(status_code=202, content={"status": "authorization_pending"})

    pending_map.pop(account_id, None)
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with begin_immediate(conn):
        conn.execute(
            """
            UPDATE email_accounts
               SET vault_secret_id = ?, status = 'ACTIVE', last_error = NULL, updated_at = ?
             WHERE id = ?;
            """,
            (res["vault_secret_id"], now_iso, account_id),
        )
    updated = conn.execute("SELECT * FROM email_accounts WHERE id = ?;", (account_id,)).fetchone()
    assert updated is not None
    return _row_to_dto(updated)
