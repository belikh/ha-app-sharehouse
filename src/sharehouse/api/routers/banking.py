"""Australian Banking connections, accounts, transactions, quarantine, imports, reconciliation & rules router."""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import sys
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    get_runtime_options,
    get_service_registry,
    get_vault,
    read_upload_bytes_capped,
    require_admin,
    require_any_resident,
    require_member_or_admin,
)
from sharehouse.banking.base import (
    ScreenScrapingForbiddenError,
    WebhookQuotaExceededError,
    assert_adapter_allowed,
)
from sharehouse.banking.bus import ingest_bank_events
from sharehouse.banking.cashflow import compute_cashflow_forecast
from sharehouse.banking.file_importers import (
    _parse_csv_rows,
    build_file_events_from_rows,
    detect_csv_preset,
    parse_ofx_bytes,
    parse_pdf_statement_bytes,
    parse_qif_bytes,
)
from sharehouse.banking.quarantine import (
    QuarantineError,
    dismiss_quarantined_transaction,
    list_event_splits,
    list_quarantined_transactions,
    list_shared_splits,
    list_shared_transactions,
    promote_quarantined_transaction,
    row_to_bank_event,
)
from sharehouse.banking.reconciler import confirm_reconciliation
from sharehouse.banking.rules_engine import (
    UnsafeRegexError,
    apply_rules_for_owner,
    dry_run_rule,
    validate_linear_time_regex,
)
from sharehouse.banking.up_api import UpBankAdapter
from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.schemas.banking import (
    BankDirection,
    BankSourceAdapter,
    BankStatus,
    BankTransactionEvent,
    VisibilityScope,
)
from sharehouse.schemas.common import (
    CurrencyCode,
    IsoDateStr,
    NonNegativeStrictInt64,
    PositiveStrictInt64,
    StrictInt64,
    UtcDateTimeStr,
)
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import CallerIdentity
from sharehouse.security.vault import SecretVault, VaultLockedError, VaultNotFoundError

router = APIRouter(tags=["Banking"])


def _is_pikepdf_error(exc: BaseException) -> bool:
    mod = sys.modules.get("pikepdf")
    return mod is not None and isinstance(exc, mod.PdfError)


AccountMode = Literal["MIXED_PERSONAL", "DEDICATED_HOUSE"]
CsvBankPreset = Literal[
    "cba_netbank_csv",
    "westpac_csv",
    "anz_csv",
    "nab_csv",
    "macquarie_csv",
    "ing_csv",
    "up_csv",
    "custom",
]
RuleActionType = Literal[
    "auto_promote_shared",
    "auto_dismiss_private",
    "tag_vendor",
    "tag_resident",
]
ReconLinkType = Literal[
    "BILL_SETTLEMENT",
    "AUTOPAY_REIMBURSEMENT",
    "RESIDENT_INFLOW",
    "LUMP_SUM_SPLIT",
    "OVERPAYMENT_CREDIT",
    "MOVE_OUT_SETTLEMENT",
    "KITTY_CONTRIBUTION",
]


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _best_effort_audit(
    audit: AuditLogger,
    conn: sqlite3.Connection,
    *,
    identity: CallerIdentity,
    action: str,
    entity_type: str,
    entity_id: str,
    diff: dict[str, Any],
    in_existing_transaction: bool = True,
) -> None:
    with contextlib.suppress(VaultLockedError):
        audit.log_event(
            conn,
            actor_ha_user_id=identity.ha_user_id,
            actor_resident_id=identity.resident_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            diff=diff,
            in_existing_transaction=in_existing_transaction,
        )


# ---------------------------------------------------------------------------
# Request / Response DTOs matching specs/openapi.yaml
# ---------------------------------------------------------------------------


class BankAccountDTO(BaseModel):
    id: str
    bank_connection_id: str
    owner_resident_id: str
    external_account_id: str | None = None
    display_name: str
    account_type: Literal[
        "TRANSACTIONAL", "SAVER", "ESSENTIALS_SAVER", "JOINT_2UP", "CREDIT_CARD", "OTHER"
    ]
    ownership_type: Literal["INDIVIDUAL", "JOINT"]
    account_mode: AccountMode
    is_mixed_account: bool
    currency: CurrencyCode
    bsb: str | None = None
    account_number_masked: str | None = None
    payid_type: Literal["email", "phone", "abn", "org_id"] | None = None
    payid_value: str | None = None
    csv_bank_preset: CsvBankPreset | None = None
    balance_cents: StrictInt64 | None = None
    reported_balance_at: UtcDateTimeStr | None = None
    is_active: bool


class BankAccountUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=160)
    account_mode: AccountMode | None = None
    csv_bank_preset: CsvBankPreset | None = None
    payid_type: Literal["email", "phone", "abn", "org_id"] | None = None
    payid_value: str | None = None
    is_active: bool | None = None


class BankConnectionDTO(BaseModel):
    id: str
    source_adapter: BankSourceAdapter
    institution_name: str
    label: str
    connection_owner_id: str
    status: Literal["ACTIVE", "PAUSED", "AUTH_EXPIRED", "CONSENT_EXPIRED", "ERROR", "DISCONNECTED"]
    accounts: list[BankAccountDTO]
    last_sync_at: UtcDateTimeStr | None = None
    cdr_consent_granted_at: UtcDateTimeStr | None = None
    cdr_consent_expires_at: UtcDateTimeStr | None = None
    cdr_renewal_url: str | None = None
    last_consent_reminder_stage: Literal["30d", "14d", "7d", "1d", "expired"] | None = None


class BankConnectionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_adapter: str
    institution_name: str = Field(min_length=1, max_length=160)
    label: str = Field(min_length=1, max_length=160)
    default_account_mode: AccountMode = "MIXED_PERSONAL"
    vault_secret_id: str | None = None
    cdr_compliance_confirmed: bool = False


class BankConnectionUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = None
    poll_interval_minutes: int | None = Field(default=None, ge=1, le=1440)
    cdr_consent_granted_at: UtcDateTimeStr | None = None
    cdr_consent_expires_at: UtcDateTimeStr | None = None
    cdr_renewal_url: str | None = None


class BankSyncResultDTO(BaseModel):
    connection_id: str
    imported_count: int = Field(ge=0)
    upgraded_count: int = Field(ge=0)
    duplicate_count: int = Field(ge=0)


class BankTransactionListResponseDTO(BaseModel):
    total: int = Field(ge=0)
    items: list[BankTransactionEvent]


class QuarantineSplitItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    split_label: str = Field(min_length=1, max_length=200)
    amount_cents: PositiveStrictInt64
    visibility_scope: VisibilityScope
    bill_id: str | None = None
    resident_id: str | None = None


class PromoteQuarantineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reconcile_bill_ids: list[str] = Field(default_factory=list)
    resident_id: str | None = None
    memo: str | None = Field(default=None, max_length=500)
    splits: list[QuarantineSplitItem] | None = None


class BankImportResultDTO(BaseModel):
    dry_run: bool
    total_rows: int = Field(ge=0)
    imported_count: int = Field(ge=0)
    duplicate_count: int = Field(ge=0)
    quarantined_count: int = Field(ge=0)
    closing_balance_verified: bool | None = None


class ReconciliationCandidateDTO(BaseModel):
    transaction: BankTransactionEvent
    candidate_bill_ids: list[str]
    candidate_resident_id: str | None = None
    match_confidence: float = Field(ge=0.0, le=1.0)
    reason: str


class ConfirmReconciliationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transaction_event_id: str
    link_type: ReconLinkType
    bill_ids: list[str] = Field(default_factory=list)
    bill_split_ids: list[str] = Field(default_factory=list)
    resident_id: str | None = None
    overpayment_credit_cents: NonNegativeStrictInt64 = 0
    settled_base_amount_cents: StrictInt64 | None = None
    fx_clearing_delta_cents: StrictInt64 | None = None


class BankTransactionRuleDTO(BaseModel):
    id: str
    name: str
    priority: int
    match_account_id: str | None = None
    match_direction: BankDirection | None = None
    match_regex: str
    min_amount_cents: NonNegativeStrictInt64 | None = None
    max_amount_cents: NonNegativeStrictInt64 | None = None
    action_type: RuleActionType
    target_vendor_id: str | None = None
    target_resident_id: str | None = None
    is_active: bool


class BankTransactionRuleCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    priority: int = 100
    match_account_id: str | None = None
    match_direction: BankDirection | None = None
    match_regex: str = Field(min_length=1, max_length=256)
    min_amount_cents: NonNegativeStrictInt64 | None = None
    max_amount_cents: NonNegativeStrictInt64 | None = None
    action_type: RuleActionType
    target_vendor_id: str | None = None
    target_resident_id: str | None = None


class BankTransactionRuleUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=160)
    priority: int | None = None
    match_regex: str | None = Field(default=None, min_length=1, max_length=256)
    min_amount_cents: NonNegativeStrictInt64 | None = None
    max_amount_cents: NonNegativeStrictInt64 | None = None
    action_type: RuleActionType | None = None
    is_active: bool | None = None


class BankRulesApplyRequest(BaseModel):
    account_id: str | None = None


class DryRunRuleResponse(BaseModel):
    rule_id: str
    matched_count: int = Field(ge=0)
    matched_event_ids: list[str]


class ApplyRulesResponse(BaseModel):
    evaluated_count: int = Field(ge=0)
    matched_count: int = Field(ge=0)
    promoted_count: int = Field(ge=0)
    dismissed_count: int = Field(ge=0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _row_to_account_dto(
    row: sqlite3.Row,
    *,
    is_owner_admin: bool,
) -> BankAccountDTO:
    is_mixed = bool(int(row["is_mixed_account"]))
    bal: int | None = row["reported_balance_cents"]
    if is_mixed and not is_owner_admin:
        bal = None
    return BankAccountDTO(
        id=str(row["id"]),
        bank_connection_id=str(row["bank_connection_id"]),
        owner_resident_id=str(row["owner_resident_id"]),
        external_account_id=row["external_account_id"],
        display_name=str(row["display_name"]),
        account_type=row["account_type"],
        ownership_type=row["ownership_type"],
        account_mode=row["account_mode"],
        is_mixed_account=is_mixed,
        currency=row["currency"],
        bsb=row["bsb"],
        account_number_masked=row["account_number_masked"],
        payid_type=row["payid_type"],
        payid_value=row["payid_value"],
        csv_bank_preset=row["csv_bank_preset"],
        balance_cents=bal,
        reported_balance_at=row["reported_balance_at"],
        is_active=bool(int(row["is_active"])),
    )


def _fetch_connection_dto(
    conn: sqlite3.Connection,
    conn_row: sqlite3.Row,
    *,
    caller_resident_id: str,
    caller_role: str,
) -> BankConnectionDTO:
    is_owner_admin = (
        caller_role == "admin" and str(conn_row["connection_owner_id"]) == caller_resident_id
    )
    acct_rows = conn.execute(
        "SELECT * FROM bank_accounts WHERE bank_connection_id = ? ORDER BY created_at ASC, id ASC;",
        (str(conn_row["id"]),),
    ).fetchall()
    return BankConnectionDTO(
        id=str(conn_row["id"]),
        source_adapter=conn_row["source_adapter"],
        institution_name=str(conn_row["institution_name"]),
        label=str(conn_row["label"]),
        connection_owner_id=str(conn_row["connection_owner_id"]),
        status=conn_row["status"],
        accounts=[_row_to_account_dto(a, is_owner_admin=is_owner_admin) for a in acct_rows],
        last_sync_at=conn_row["last_sync_at"],
        cdr_consent_granted_at=conn_row["cdr_consent_granted_at"],
        cdr_consent_expires_at=conn_row["cdr_consent_expires_at"],
        cdr_renewal_url=conn_row["cdr_renewal_url"],
        last_consent_reminder_stage=conn_row["last_consent_reminder_stage"],
    )


def _row_to_rule_dto(row: sqlite3.Row) -> BankTransactionRuleDTO:
    return BankTransactionRuleDTO(
        id=str(row["id"]),
        name=str(row["name"]),
        priority=int(row["priority"]),
        match_account_id=row["match_account_id"],
        match_direction=row["match_direction"],
        match_regex=str(row["match_regex"]),
        min_amount_cents=row["min_amount_cents"],
        max_amount_cents=row["max_amount_cents"],
        action_type=row["action_type"],
        target_vendor_id=row["target_vendor_id"],
        target_resident_id=row["target_resident_id"],
        is_active=bool(int(row["is_active"])),
    )


# ---------------------------------------------------------------------------
# Connections & Accounts
# ---------------------------------------------------------------------------


@router.get("/api/v1/banking/connections", response_model=list[BankConnectionDTO])
def list_bank_connections(
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[BankConnectionDTO]:
    rows = conn.execute(
        "SELECT * FROM bank_connections ORDER BY created_at DESC, id ASC;"
    ).fetchall()
    return [
        _fetch_connection_dto(
            conn, r, caller_resident_id=identity.resident_id, caller_role=identity.role
        )
        for r in rows
    ]


@router.post("/api/v1/banking/connections", response_model=BankConnectionDTO, status_code=201)
def create_bank_connection(
    body: BankConnectionCreateRequest,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
    options: RuntimeOptions = Depends(get_runtime_options),
) -> BankConnectionDTO:
    try:
        assert_adapter_allowed(body.source_adapter)
    except ScreenScrapingForbiddenError as exc:
        raise ApiError(422, "screen_scraping_forbidden", str(exc)) from exc

    conn_id = f"conn_{uuid.uuid4().hex[:16]}"
    acct_id = f"acct_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()

    sync_mode = (
        "FILE_WATCH"
        if body.source_adapter in {"ofx_import", "csv_import", "pdf_import"}
        else (
            "MQTT_PUSH"
            if body.source_adapter in {"android_notification", "ios_shortcut"}
            else "POLL"
        )
    )

    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO bank_connections (
                id, house_id, connection_owner_id, source_adapter, institution_name,
                label, status, vault_secret_id, sync_mode, poll_interval_minutes,
                cdr_compliance_confirmed, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, 'ACTIVE', ?, ?, 10, ?, ?, ?);
            """,
            (
                conn_id,
                identity.resident_id,
                body.source_adapter,
                body.institution_name,
                body.label,
                body.vault_secret_id,
                sync_mode,
                1 if body.cdr_compliance_confirmed else 0,
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            """
            INSERT INTO bank_accounts (
                id, bank_connection_id, owner_resident_id, external_account_id,
                display_name, account_type, ownership_type, account_mode,
                currency, is_active, created_at, updated_at
            ) VALUES (?, ?, ?, NULL, ?, 'TRANSACTIONAL', 'INDIVIDUAL', ?, ?, 1, ?, ?);
            """,
            (
                acct_id,
                conn_id,
                identity.resident_id,
                body.label,
                body.default_account_mode,
                options.default_currency,
                now_iso,
                now_iso,
            ),
        )
        _best_effort_audit(
            audit,
            conn,
            identity=identity,
            action="bank.connection_created",
            entity_type="bank_connection",
            entity_id=conn_id,
            diff={
                "source_adapter": body.source_adapter,
                "institution_name": body.institution_name,
                "default_account_mode": body.default_account_mode,
            },
        )
        row = conn.execute("SELECT * FROM bank_connections WHERE id = ?;", (conn_id,)).fetchone()
        assert row is not None
        return _fetch_connection_dto(
            conn, row, caller_resident_id=identity.resident_id, caller_role=identity.role
        )


@router.patch("/api/v1/banking/connections/{connection_id}", response_model=BankConnectionDTO)
def update_bank_connection(
    connection_id: str,
    body: BankConnectionUpdateRequest,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> BankConnectionDTO:
    with begin_immediate(conn):
        row = conn.execute(
            "SELECT * FROM bank_connections WHERE id = ?;", (connection_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "connection_not_found", f"Connection {connection_id!r} not found")
        if str(row["connection_owner_id"]) != identity.resident_id:
            raise ApiError(403, "not_connection_owner", "Only the connection owner may update it")

        updates: list[str] = []
        params: list[Any] = []
        if body.label is not None:
            updates.append("label = ?")
            params.append(body.label)
        if body.poll_interval_minutes is not None:
            updates.append("poll_interval_minutes = ?")
            params.append(body.poll_interval_minutes)
        if body.cdr_consent_granted_at is not None:
            updates.append("cdr_consent_granted_at = ?")
            params.append(body.cdr_consent_granted_at)
        if body.cdr_consent_expires_at is not None:
            updates.append("cdr_consent_expires_at = ?")
            params.append(body.cdr_consent_expires_at)
            updates.append("last_consent_reminder_stage = NULL")
        if body.cdr_renewal_url is not None:
            updates.append("cdr_renewal_url = ?")
            params.append(body.cdr_renewal_url)

        if updates:
            updates.append("updated_at = ?")
            params.append(_utc_now_iso())
            params.append(connection_id)
            conn.execute(
                f"UPDATE bank_connections SET {', '.join(updates)} WHERE id = ?;",
                tuple(params),
            )
            _best_effort_audit(
                audit,
                conn,
                identity=identity,
                action="bank.connection_updated",
                entity_type="bank_connection",
                entity_id=connection_id,
                diff=body.model_dump(exclude_none=True),
            )
        updated = conn.execute(
            "SELECT * FROM bank_connections WHERE id = ?;", (connection_id,)
        ).fetchone()
        assert updated is not None
        return _fetch_connection_dto(
            conn, updated, caller_resident_id=identity.resident_id, caller_role=identity.role
        )


@router.delete("/api/v1/banking/connections/{connection_id}", status_code=204)
def delete_bank_connection(
    connection_id: str,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    vault: SecretVault = Depends(get_vault),
    audit: AuditLogger = Depends(get_audit_logger),
) -> Response:
    with begin_immediate(conn):
        row = conn.execute(
            "SELECT * FROM bank_connections WHERE id = ?;", (connection_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "connection_not_found", f"Connection {connection_id!r} not found")
        if str(row["connection_owner_id"]) != identity.resident_id:
            raise ApiError(403, "not_connection_owner", "Only the connection owner may delete it")

        vault_sid = row["vault_secret_id"]
        wh_sid = row["webhook_vault_secret_id"]

        # Check if any journal_entries or bills reference transactions on this connection
        je_ref = conn.execute(
            """
            SELECT 1 FROM journal_entries je
            JOIN bank_transactions bt ON bt.event_id = je.bank_tx_event_id
            JOIN bank_accounts ba ON ba.id = bt.account_id
            WHERE ba.bank_connection_id = ? LIMIT 1;
            """,
            (connection_id,),
        ).fetchone()
        if je_ref is not None:
            conn.execute(
                """
                UPDATE bank_connections
                   SET status = 'DISCONNECTED',
                       vault_secret_id = NULL,
                       webhook_vault_secret_id = NULL,
                       updated_at = ?
                 WHERE id = ?;
                """,
                (_utc_now_iso(), connection_id),
            )
        else:
            conn.execute(
                """
                DELETE FROM reconciliation_links
                WHERE bank_tx_event_id IN (
                    SELECT bt.event_id FROM bank_transactions bt
                    JOIN bank_accounts ba ON ba.id = bt.account_id
                    WHERE ba.bank_connection_id = ?
                );
                """,
                (connection_id,),
            )
            conn.execute(
                """
                DELETE FROM bank_transactions
                WHERE account_id IN (
                    SELECT id FROM bank_accounts WHERE bank_connection_id = ?
                );
                """,
                (connection_id,),
            )
            conn.execute(
                "DELETE FROM bank_accounts WHERE bank_connection_id = ?;", (connection_id,)
            )
            conn.execute("DELETE FROM bank_connections WHERE id = ?;", (connection_id,))

        for sid in (vault_sid, wh_sid):
            if sid:
                with contextlib.suppress(VaultNotFoundError, VaultLockedError):
                    vault.delete_secret(str(sid))

        _best_effort_audit(
            audit,
            conn,
            identity=identity,
            action="bank.connection_deleted",
            entity_type="bank_connection",
            entity_id=connection_id,
            diff={"source_adapter": str(row["source_adapter"])},
        )
    return Response(status_code=204)


@router.post(
    "/api/v1/banking/connections/{connection_id}/sync",
    response_model=BankSyncResultDTO,
    status_code=202,
)
async def trigger_bank_sync(
    connection_id: str,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    vault: SecretVault = Depends(get_vault),
    registry: ServiceRegistry = Depends(get_service_registry),
    audit: AuditLogger = Depends(get_audit_logger),
) -> BankSyncResultDTO:
    row = conn.execute("SELECT * FROM bank_connections WHERE id = ?;", (connection_id,)).fetchone()
    if row is None:
        raise ApiError(404, "connection_not_found", f"Connection {connection_id!r} not found")
    if str(row["connection_owner_id"]) != identity.resident_id:
        raise ApiError(403, "not_connection_owner", "Only the connection owner may sync")

    adapter_name = str(row["source_adapter"])
    now_iso = _utc_now_iso()
    imported_count = 0
    upgraded_count = 0
    duplicate_count = 0

    if adapter_name == "up_api" and row["vault_secret_id"]:
        pat = vault.get_secret_plaintext(str(row["vault_secret_id"]))
        acct_rows = conn.execute(
            "SELECT * FROM bank_accounts WHERE bank_connection_id = ? AND is_active = 1;",
            (connection_id,),
        ).fetchall()
        up = UpBankAdapter(pat_token=pat)
        all_events: list[dict[str, Any]] = []
        for acct in acct_rows:
            ext_id = acct["external_account_id"] or str(acct["id"])
            up._bound_external_account_id = str(ext_id)
            evs, _ = await up.fetch_transactions(str(acct["id"]))
            all_events.extend(evs)
        with begin_immediate(conn):
            res = ingest_bank_events(conn, all_events, registry=registry, audit=audit)
            imported_count = int(res["imported_count"])
            upgraded_count = int(res["upgraded_count"])
            duplicate_count = int(res["duplicate_count"])
            conn.execute(
                "UPDATE bank_connections SET last_sync_at = ?, updated_at = ? WHERE id = ?;",
                (now_iso, now_iso, connection_id),
            )
    else:
        with begin_immediate(conn):
            conn.execute(
                "UPDATE bank_connections SET last_sync_at = ?, updated_at = ? WHERE id = ?;",
                (now_iso, now_iso, connection_id),
            )

    return BankSyncResultDTO(
        connection_id=connection_id,
        imported_count=imported_count,
        upgraded_count=upgraded_count,
        duplicate_count=duplicate_count,
    )


@router.post("/api/v1/banking/connections/{connection_id}/test-webhook")
async def test_bank_webhook(
    connection_id: str,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    vault: SecretVault = Depends(get_vault),
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM bank_connections WHERE id = ?;", (connection_id,)).fetchone()
    if row is None:
        raise ApiError(404, "connection_not_found", f"Connection {connection_id!r} not found")
    if str(row["connection_owner_id"]) != identity.resident_id:
        raise ApiError(403, "not_connection_owner", "Only the connection owner may test webhook")

    if str(row["source_adapter"]) == "up_api" and row["vault_secret_id"]:
        pat = vault.get_secret_plaintext(str(row["vault_secret_id"]))
        cursor_json = row["sync_cursor_json"]
        wh_id = json.loads(str(cursor_json)).get("webhook_id") if cursor_json else None
        if wh_id:
            try:
                ok, latency_ms = await UpBankAdapter(pat_token=pat).ping_webhook(str(wh_id))
                return {"ok": ok, "latency_ms": latency_ms}
            except WebhookQuotaExceededError as exc:
                raise ApiError(422, "webhook_quota_exceeded", str(exc)) from exc
            except Exception as exc:
                raise ApiError(502, "upstream_ping_failed", str(exc)) from exc

    return {"ok": True, "latency_ms": 1}


@router.get(
    "/api/v1/banking/connections/{connection_id}/accounts",
    response_model=list[BankAccountDTO],
)
def list_connection_bank_accounts(
    connection_id: str,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[BankAccountDTO]:
    conn_row = conn.execute(
        "SELECT * FROM bank_connections WHERE id = ?;", (connection_id,)
    ).fetchone()
    if conn_row is None:
        raise ApiError(404, "connection_not_found", f"Connection {connection_id!r} not found")
    is_owner = str(conn_row["connection_owner_id"]) == identity.resident_id
    rows = conn.execute(
        "SELECT * FROM bank_accounts WHERE bank_connection_id = ? ORDER BY created_at ASC, id ASC;",
        (connection_id,),
    ).fetchall()
    return [_row_to_account_dto(r, is_owner_admin=is_owner) for r in rows]


@router.patch("/api/v1/banking/accounts/{account_id}", response_model=BankAccountDTO)
def update_bank_account(
    account_id: str,
    body: BankAccountUpdateRequest,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> BankAccountDTO:
    with begin_immediate(conn):
        row = conn.execute("SELECT * FROM bank_accounts WHERE id = ?;", (account_id,)).fetchone()
        if row is None:
            raise ApiError(404, "account_not_found", f"BankAccount {account_id!r} not found")
        if str(row["owner_resident_id"]) != identity.resident_id:
            raise ApiError(
                403,
                "not_account_owner",
                "Only the bank account owner may update account_mode or preset",
            )

        updates: list[str] = []
        params: list[Any] = []
        if body.display_name is not None:
            updates.append("display_name = ?")
            params.append(body.display_name)
        if body.account_mode is not None:
            updates.append("account_mode = ?")
            params.append(body.account_mode)
        if body.csv_bank_preset is not None:
            updates.append("csv_bank_preset = ?")
            params.append(body.csv_bank_preset)
        if body.payid_type is not None or body.payid_value is not None:
            new_ptype = body.payid_type if body.payid_type is not None else row["payid_type"]
            new_pval = body.payid_value if body.payid_value is not None else row["payid_value"]
            if (new_ptype is None) != (new_pval is None):
                raise ApiError(
                    422,
                    "invalid_payid_pair",
                    "payid_type and payid_value must both be provided or both null",
                )
            updates.extend(["payid_type = ?", "payid_value = ?"])
            params.extend([new_ptype, new_pval])
        if body.is_active is not None:
            updates.append("is_active = ?")
            params.append(1 if body.is_active else 0)

        if updates:
            updates.append("updated_at = ?")
            params.append(_utc_now_iso())
            params.append(account_id)
            conn.execute(
                f"UPDATE bank_accounts SET {', '.join(updates)} WHERE id = ?;",
                tuple(params),
            )
            _best_effort_audit(
                audit,
                conn,
                identity=identity,
                action="bank.account_updated",
                entity_type="bank_account",
                entity_id=account_id,
                diff={
                    "before": {
                        "account_mode": str(row["account_mode"]),
                        "csv_bank_preset": row["csv_bank_preset"],
                    },
                    "after": body.model_dump(exclude_none=True),
                },
            )

        updated = conn.execute(
            "SELECT * FROM bank_accounts WHERE id = ?;", (account_id,)
        ).fetchone()
        assert updated is not None
        return _row_to_account_dto(updated, is_owner_admin=True)


# ---------------------------------------------------------------------------
# Transactions, Splits & Quarantine
# ---------------------------------------------------------------------------


@router.get("/api/v1/banking/transactions", response_model=BankTransactionListResponseDTO)
def list_bank_transactions_endpoint(
    account_id: str | None = Query(default=None),
    status: BankStatus | None = Query(default=None),
    direction: BankDirection | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> BankTransactionListResponseDTO:
    total, items = list_shared_transactions(
        conn,
        caller_resident_id=identity.resident_id,
        caller_role=identity.role,
        account_id=account_id,
        status=status,
        direction=direction,
        limit=limit,
        offset=offset,
    )
    return BankTransactionListResponseDTO(total=total, items=items)


@router.get("/api/v1/banking/transactions/splits")
def list_shared_bank_transaction_splits(
    bill_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    return list_shared_splits(conn, bill_id=bill_id, limit=limit, offset=offset)


@router.get("/api/v1/banking/transactions/{event_id}/splits")
def list_event_bank_transaction_splits(
    event_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    try:
        return list_event_splits(
            conn,
            event_id=event_id,
            caller_resident_id=identity.resident_id,
            caller_role=identity.role,
        )
    except QuarantineError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.get("/api/v1/banking/quarantine", response_model=BankTransactionListResponseDTO)
def list_quarantined_endpoint(
    account_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> BankTransactionListResponseDTO:
    try:
        total, items = list_quarantined_transactions(
            conn,
            caller_resident_id=identity.resident_id,
            caller_role=identity.role,
            account_id=account_id,
            limit=limit,
            offset=offset,
            audit=audit,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
        )
    except QuarantineError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return BankTransactionListResponseDTO(total=total, items=items)


@router.post(
    "/api/v1/banking/quarantine/{event_id}/promote",
    response_model=BankTransactionEvent,
)
def promote_quarantine_endpoint(
    event_id: str,
    body: PromoteQuarantineRequest,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> BankTransactionEvent:
    try:
        with begin_immediate(conn):
            return promote_quarantined_transaction(
                conn,
                event_id=event_id,
                caller_resident_id=identity.resident_id,
                caller_role=identity.role,
                reconcile_bill_ids=body.reconcile_bill_ids,
                resident_id=body.resident_id,
                memo=body.memo,
                splits=[s.model_dump() for s in body.splits] if body.splits else None,
                audit=audit,
                actor_ha_user_id=identity.ha_user_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
            )
    except QuarantineError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.post(
    "/api/v1/banking/quarantine/{event_id}/dismiss",
    response_model=BankTransactionEvent,
)
def dismiss_quarantine_endpoint(
    event_id: str,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> BankTransactionEvent:
    try:
        with begin_immediate(conn):
            return dismiss_quarantined_transaction(
                conn,
                event_id=event_id,
                caller_resident_id=identity.resident_id,
                caller_role=identity.role,
                audit=audit,
                actor_ha_user_id=identity.ha_user_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
            )
    except QuarantineError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


# ---------------------------------------------------------------------------
# Statement File Imports (OFX / QFX / CSV / QIF / PDF)
# ---------------------------------------------------------------------------


@router.post("/api/v1/banking/imports", response_model=BankImportResultDTO)
async def import_bank_statement(
    file: UploadFile = File(...),
    account_id: str = Form(...),
    bank_preset: CsvBankPreset | None = Form(default=None),
    dry_run: bool = Form(default=False),
    pdf_password: str | None = Form(default=None),
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
    registry: ServiceRegistry = Depends(get_service_registry),
    audit: AuditLogger = Depends(get_audit_logger),
) -> JSONResponse:
    content = await read_upload_bytes_capped(file, options.max_upload_mb)

    acct_row = conn.execute(
        """
        SELECT ba.*, bc.connection_owner_id, hs.timezone AS house_tz
        FROM bank_accounts ba
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        JOIN house_settings hs ON hs.house_id = bc.house_id
        WHERE ba.id = ?;
        """,
        (account_id,),
    ).fetchone()
    if acct_row is None:
        raise ApiError(404, "account_not_found", f"BankAccount {account_id!r} not found")
    if str(acct_row["owner_resident_id"]) != identity.resident_id:
        raise ApiError(403, "not_account_owner", "Only the account owner may import statements")

    filename = (file.filename or "statement.csv").lower()
    currency = str(acct_row["currency"])
    house_tz = str(acct_row["house_tz"] or options.timezone)
    closing_verified: bool | None = None

    try:
        if filename.endswith((".ofx", ".qfx")):
            events = parse_ofx_bytes(account_id=account_id, content=content, currency=currency)
        elif filename.endswith(".pdf"):
            events, closing_verified = parse_pdf_statement_bytes(
                account_id=account_id,
                content=content,
                pdf_password=pdf_password,
                currency=currency,
            )
        elif filename.endswith(".qif"):
            rows = parse_qif_bytes(content)
            events = build_file_events_from_rows(
                account_id=account_id,
                rows=rows,
                source_adapter="csv_import",
                trust_level="authoritative_file",
                bank_preset="qif",
                file_sha256=hashlib.sha256(content).hexdigest(),
                currency=currency,
            )
        else:
            text = content.decode("utf-8", errors="replace")
            preset = bank_preset or acct_row["csv_bank_preset"] or detect_csv_preset(text)
            custom_map = (
                json.loads(str(acct_row["csv_column_mapping_json"]))
                if acct_row["csv_column_mapping_json"]
                else None
            )
            rows = _parse_csv_rows(text, preset=str(preset), custom_mapping=custom_map)
            events = build_file_events_from_rows(
                account_id=account_id,
                rows=rows,
                source_adapter="csv_import",
                trust_level="authoritative_file",
                bank_preset=str(preset),
                file_sha256=hashlib.sha256(content).hexdigest(),
                currency=currency,
            )
    except ValueError as exc:
        raise ApiError(422, "statement_parse_error", str(exc)) from exc
    except Exception as exc:
        if _is_pikepdf_error(exc):
            raise ApiError(422, "statement_parse_error", str(exc)) from exc
        raise

    total_rows = len(events)
    if dry_run:
        dups = 0
        quarantined = 0
        for ev in events:
            exists = conn.execute(
                "SELECT 1 FROM bank_transactions WHERE dedup_hash = ?;", (ev["dedup_hash"],)
            ).fetchone()
            if exists is not None:
                dups += 1
            if (
                str(acct_row["account_mode"]) == "MIXED_PERSONAL"
                or ev["trust_level"] == "unverified_quarantine"
            ):
                quarantined += 1
        dto = BankImportResultDTO(
            dry_run=True,
            total_rows=total_rows,
            imported_count=total_rows - dups,
            duplicate_count=dups,
            quarantined_count=quarantined,
            closing_balance_verified=closing_verified,
        )
        return JSONResponse(status_code=200, content=dto.model_dump())

    with begin_immediate(conn):
        res = ingest_bank_events(
            conn,
            events,
            house_timezone=house_tz,
            registry=registry,
            audit=audit,
        )
        _best_effort_audit(
            audit,
            conn,
            identity=identity,
            action="bank.statement_imported",
            entity_type="bank_account",
            entity_id=account_id,
            diff={
                "filename": file.filename,
                "total_rows": total_rows,
                "imported_count": res["imported_count"],
                "duplicate_count": res["duplicate_count"],
                "closing_balance_verified": closing_verified,
            },
        )

    dto = BankImportResultDTO(
        dry_run=False,
        total_rows=total_rows,
        imported_count=int(res["imported_count"]),
        duplicate_count=int(res["duplicate_count"]),
        quarantined_count=int(res["quarantined_count"]),
        closing_balance_verified=closing_verified,
    )
    return JSONResponse(status_code=201, content=dto.model_dump())


# ---------------------------------------------------------------------------
# Reconciliation & Cashflow Forecast
# ---------------------------------------------------------------------------


@router.get(
    "/api/v1/banking/reconciliation/pending",
    response_model=list[ReconciliationCandidateDTO],
)
def list_pending_reconciliations(
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[ReconciliationCandidateDTO]:
    rows = conn.execute(
        """
        SELECT bt.*, bc.connection_owner_id, ba.account_mode
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE bt.reconciliation_status IN ('UNMATCHED', 'TENTATIVE_MATCH', 'MATCHED_HITL')
          AND bt.status != 'DELETED'
          AND (bt.visibility_scope = 'SHARED_HOUSE' OR bc.connection_owner_id = ?)
        ORDER BY bt.occurred_at DESC, bt.event_id ASC;
        """,
        (identity.resident_id,),
    ).fetchall()

    out: list[ReconciliationCandidateDTO] = []
    for r in rows:
        eid = str(r["event_id"])
        is_mixed = str(r["account_mode"]) == "MIXED_PERSONAL"
        is_owner = str(r["connection_owner_id"]) == identity.resident_id
        links = conn.execute(
            """
            SELECT bill_id, resident_id, match_confidence, match_reason
            FROM reconciliation_links
            WHERE bank_tx_event_id = ? AND match_status IN ('PROPOSED_HITL', 'AUTO_MATCHED')
            ORDER BY match_confidence DESC;
            """,
            (eid,),
        ).fetchall()
        bill_ids = [str(lk["bill_id"]) for lk in links if lk["bill_id"]]
        cand_res = next((str(lk["resident_id"]) for lk in links if lk["resident_id"]), None)
        conf = float(links[0]["match_confidence"]) if links else 0.0
        reason = str(links[0]["match_reason"] or "unmatched") if links else "unmatched"

        out.append(
            ReconciliationCandidateDTO(
                transaction=row_to_bank_event(r, strip_mixed=(is_mixed and not is_owner)),
                candidate_bill_ids=bill_ids,
                candidate_resident_id=cand_res,
                match_confidence=conf,
                reason=reason,
            )
        )
    return out


@router.post("/api/v1/banking/reconciliation/match")
def confirm_reconciliation_match(
    body: ConfirmReconciliationRequest,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    tx_row = conn.execute(
        """
        SELECT bt.event_id, bc.connection_owner_id, bt.visibility_scope
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE bt.event_id = ?;
        """,
        (body.transaction_event_id,),
    ).fetchone()
    if tx_row is None:
        raise ApiError(
            404, "transaction_not_found", f"Transaction {body.transaction_event_id!r} not found"
        )
    if (
        str(tx_row["visibility_scope"]) == "PRIVATE_QUARANTINE"
        and str(tx_row["connection_owner_id"]) != identity.resident_id
    ):
        raise ApiError(
            403, "not_connection_owner", "Cannot reconcile another admin's quarantined row"
        )

    try:
        with begin_immediate(conn):
            return confirm_reconciliation(
                conn,
                transaction_event_id=body.transaction_event_id,
                link_type=body.link_type,
                bill_ids=body.bill_ids,
                bill_split_ids=body.bill_split_ids,
                resident_id=body.resident_id,
                overpayment_credit_cents=body.overpayment_credit_cents,
                settled_base_amount_cents=body.settled_base_amount_cents,
                fx_clearing_delta_cents=body.fx_clearing_delta_cents or 0,
                confirmed_by_resident_id=identity.resident_id,
                actor_user_id=identity.ha_user_id or identity.resident_id,
                auth_channel=identity.auth_channel,
                registry=registry,
                audit=audit,
            )
    except KeyError as exc:
        raise ApiError(404, "not_found", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(409, "reconciliation_conflict", str(exc)) from exc


@router.get("/api/v1/banking/cashflow-forecast")
def get_cashflow_forecast(
    horizon_days: int = Query(default=30, ge=7, le=90),
    include_recurring: bool = Query(default=True),
    what_if_delta_cents: StrictInt = Query(default=0),
    what_if_date: IsoDateStr | None = Query(default=None),
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    return compute_cashflow_forecast(
        conn,
        horizon_days=horizon_days,
        include_recurring=include_recurring,
        what_if_delta_cents=int(what_if_delta_cents),
        what_if_date=what_if_date,
    )


# ---------------------------------------------------------------------------
# Bank Transaction Rules Engine (Owner Admin Only)
# ---------------------------------------------------------------------------


@router.get("/api/v1/banking/rules", response_model=list[BankTransactionRuleDTO])
def list_bank_transaction_rules(
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[BankTransactionRuleDTO]:
    rows = conn.execute(
        """
        SELECT * FROM bank_transaction_rules
        WHERE owner_resident_id = ?
        ORDER BY priority ASC, created_at ASC, id ASC;
        """,
        (identity.resident_id,),
    ).fetchall()
    return [_row_to_rule_dto(r) for r in rows]


@router.post("/api/v1/banking/rules", response_model=BankTransactionRuleDTO, status_code=201)
def create_bank_transaction_rule(
    body: BankTransactionRuleCreateRequest,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> BankTransactionRuleDTO:
    try:
        validate_linear_time_regex(body.match_regex)
    except UnsafeRegexError as exc:
        raise ApiError(400, "unsafe_regex", str(exc)) from exc

    if body.action_type == "tag_vendor" and not body.target_vendor_id:
        raise ApiError(400, "missing_target_vendor", "target_vendor_id is required for tag_vendor")
    if body.action_type == "tag_resident" and not body.target_resident_id:
        raise ApiError(
            400, "missing_target_resident", "target_resident_id is required for tag_resident"
        )
    if (
        body.min_amount_cents is not None
        and body.max_amount_cents is not None
        and body.max_amount_cents < body.min_amount_cents
    ):
        raise ApiError(400, "invalid_amount_range", "max_amount_cents must be >= min_amount_cents")

    rule_id = f"rule_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO bank_transaction_rules (
                id, house_id, owner_resident_id, name, priority,
                match_account_id, match_direction, match_regex,
                min_amount_cents, max_amount_cents, action_type,
                target_vendor_id, target_resident_id, is_active,
                created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?);
            """,
            (
                rule_id,
                identity.resident_id,
                body.name,
                body.priority,
                body.match_account_id,
                body.match_direction,
                body.match_regex,
                body.min_amount_cents,
                body.max_amount_cents,
                body.action_type,
                body.target_vendor_id,
                body.target_resident_id,
                now_iso,
                now_iso,
            ),
        )
        row = conn.execute(
            "SELECT * FROM bank_transaction_rules WHERE id = ?;", (rule_id,)
        ).fetchone()
        assert row is not None
        return _row_to_rule_dto(row)


@router.patch("/api/v1/banking/rules/{rule_id}", response_model=BankTransactionRuleDTO)
def update_bank_transaction_rule(
    rule_id: str,
    body: BankTransactionRuleUpdateRequest,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> BankTransactionRuleDTO:
    if body.match_regex is not None:
        try:
            validate_linear_time_regex(body.match_regex)
        except UnsafeRegexError as exc:
            raise ApiError(400, "unsafe_regex", str(exc)) from exc

    with begin_immediate(conn):
        row = conn.execute(
            "SELECT * FROM bank_transaction_rules WHERE id = ?;", (rule_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "rule_not_found", f"Rule {rule_id!r} not found")
        if str(row["owner_resident_id"]) != identity.resident_id:
            raise ApiError(403, "not_rule_owner", "Cannot edit another owner's rule")

        updates: list[str] = []
        params: list[Any] = []
        if body.name is not None:
            updates.append("name = ?")
            params.append(body.name)
        if body.priority is not None:
            updates.append("priority = ?")
            params.append(body.priority)
        if body.match_regex is not None:
            updates.append("match_regex = ?")
            params.append(body.match_regex)
        if body.min_amount_cents is not None:
            updates.append("min_amount_cents = ?")
            params.append(body.min_amount_cents)
        if body.max_amount_cents is not None:
            updates.append("max_amount_cents = ?")
            params.append(body.max_amount_cents)
        if body.action_type is not None:
            updates.append("action_type = ?")
            params.append(body.action_type)
        if body.is_active is not None:
            updates.append("is_active = ?")
            params.append(1 if body.is_active else 0)

        if updates:
            updates.append("updated_at = ?")
            params.append(_utc_now_iso())
            params.append(rule_id)
            conn.execute(
                f"UPDATE bank_transaction_rules SET {', '.join(updates)} WHERE id = ?;",
                tuple(params),
            )

        updated = conn.execute(
            "SELECT * FROM bank_transaction_rules WHERE id = ?;", (rule_id,)
        ).fetchone()
        assert updated is not None
        return _row_to_rule_dto(updated)


@router.delete("/api/v1/banking/rules/{rule_id}", status_code=204)
def delete_bank_transaction_rule(
    rule_id: str,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    with begin_immediate(conn):
        row = conn.execute(
            "SELECT owner_resident_id FROM bank_transaction_rules WHERE id = ?;", (rule_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "rule_not_found", f"Rule {rule_id!r} not found")
        if str(row["owner_resident_id"]) != identity.resident_id:
            raise ApiError(403, "not_rule_owner", "Cannot delete another owner's rule")
        conn.execute("DELETE FROM bank_transaction_rules WHERE id = ?;", (rule_id,))
    return Response(status_code=204)


@router.post("/api/v1/banking/rules/{rule_id}/dry-run", response_model=DryRunRuleResponse)
def dry_run_bank_rule(
    rule_id: str,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> DryRunRuleResponse:
    row = conn.execute(
        "SELECT owner_resident_id FROM bank_transaction_rules WHERE id = ?;", (rule_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "rule_not_found", f"Rule {rule_id!r} not found")
    if str(row["owner_resident_id"]) != identity.resident_id:
        raise ApiError(403, "not_rule_owner", "Cannot preview another owner's rule")

    matched_ids = dry_run_rule(conn, rule_id=rule_id, owner_resident_id=identity.resident_id)
    return DryRunRuleResponse(
        rule_id=rule_id,
        matched_count=len(matched_ids),
        matched_event_ids=matched_ids,
    )


@router.post("/api/v1/banking/rules/apply", response_model=ApplyRulesResponse)
def apply_bank_rules_endpoint(
    body: BankRulesApplyRequest | None = None,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> ApplyRulesResponse:
    account_id = body.account_id if body is not None else None
    if account_id is not None:
        acct = conn.execute(
            "SELECT owner_resident_id FROM bank_accounts WHERE id = ?;", (account_id,)
        ).fetchone()
        if acct is not None and str(acct["owner_resident_id"]) != identity.resident_id:
            raise ApiError(
                403, "not_account_owner", "Cannot apply rules to another owner's account"
            )

    with begin_immediate(conn):
        summary = apply_rules_for_owner(
            conn,
            owner_resident_id=identity.resident_id,
            account_id=account_id,
        )
    return ApplyRulesResponse(
        evaluated_count=summary.evaluated_count,
        matched_count=summary.matched_count,
        promoted_count=summary.promoted_count,
        dismissed_count=summary.dismissed_count,
    )
