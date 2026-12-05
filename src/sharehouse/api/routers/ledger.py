"""Double-entry ledger balances, journal entries, debt simplification, payments & kitty router."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    get_service_registry,
    require_admin,
    require_any_resident,
    require_member_or_admin,
)
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.ledger.coa import (
    ACCT_HOUSE_BANK,
    ACCT_HOUSE_KITTY_CASH,
    ACCT_HOUSE_KITTY_RESERVE,
    ACCT_VENDOR_PAYABLES,
)
from sharehouse.ledger.debt_simplifier import (
    SimplificationAlgorithm,
    compute_operational_balances_for_simplification,
    simplify_debts,
)
from sharehouse.ledger.service import LedgerError, LedgerLineInput, LedgerService
from sharehouse.schemas.common import (
    CurrencyCode,
    IsoDateStr,
    PositiveStrictInt64,
    SettlementMode,
)
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import (
    CallerIdentity,
    date_range_overlaps_occupancy,
    get_former_tenant_occupancy_windows,
)
from sharehouse.security.vault import VaultLockedError

router = APIRouter(tags=["Ledger"])


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class ReverseEntryRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memo: str = Field(min_length=1, max_length=500)


class RecordPaymentRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    payment_type: str = Field(pattern="^(resident_inflow|vendor_payment|peer_settlement)$")
    amount_cents: PositiveStrictInt64
    currency: CurrencyCode
    resident_id: str | None = None
    counterparty_resident_id: str | None = None
    bill_ids: list[str] = Field(default_factory=list)
    osko_reference: str | None = Field(default=None, max_length=280)
    effective_date: IsoDateStr
    proof_attachment_id: str | None = None


class RejectPaymentRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rejection_reason: str = Field(min_length=1, max_length=500)


class KittyContributionRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    per_resident_cents: PositiveStrictInt64
    resident_ids: list[str] = Field(min_length=1)
    effective_date: IsoDateStr
    memo: str = Field(default="", max_length=500)


class KittySpendRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_cents: PositiveStrictInt64
    description: str = Field(min_length=1, max_length=300)
    funded_from: str = Field(pattern="^(kitty_cash|resident_reimbursement)$")
    paid_by_resident_id: str | None = None


def _get_ledger_service(registry: ServiceRegistry) -> LedgerService:
    if isinstance(registry.ledger, LedgerService):
        return registry.ledger
    return LedgerService(registry=registry)


def _load_journal_entry_dto(conn: sqlite3.Connection, entry_id: str) -> dict[str, Any]:
    je = conn.execute("SELECT * FROM journal_entries WHERE id = ?;", (entry_id,)).fetchone()
    if je is None:
        raise ApiError(404, "entry_not_found", f"JournalEntry {entry_id!r} not found")
    lines = conn.execute(
        "SELECT * FROM ledger_lines WHERE journal_entry_id = ? ORDER BY id ASC;",
        (entry_id,),
    ).fetchall()
    return {
        "id": str(je["id"]),
        "entry_number": int(je["entry_number"]),
        "entry_type": str(je["entry_type"]),
        "is_posted": bool(int(je["is_posted"])),
        "reverses_entry_id": je["reverses_entry_id"],
        "bill_id": je["bill_id"],
        "bank_tx_event_id": je["bank_tx_event_id"],
        "currency": str(je["currency"]),
        "effective_date": str(je["effective_date"]),
        "posted_at_utc": str(je["posted_at_utc"]),
        "created_by_ha_user_id": str(je["created_by_ha_user_id"]),
        "memo": str(je["memo"]),
        "lines": [
            {
                "id": str(lr["id"]),
                "account_code": str(lr["account_code"]),
                "resident_id": lr["resident_id"],
                "vendor_id": lr["vendor_id"],
                "bank_account_id": lr["bank_account_id"],
                "debit_cents": int(lr["debit_cents"]),
                "credit_cents": int(lr["credit_cents"]),
                "cent_debt_delta_micro_units": int(lr["cent_debt_delta_micro_units"]),
                "memo": lr["memo"],
            }
            for lr in lines
        ],
    }


@router.get("/api/v1/ledger/balances")
def get_ledger_balances(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot access ledger balances")
    ledger = _get_ledger_service(registry)
    summary = ledger.get_ledger_summary(conn, house_id="default")
    if identity.role == "former_tenant":
        summary["residents"] = [
            r for r in summary["residents"] if r["resident_id"] == identity.resident_id
        ]
    return summary


@router.get("/api/v1/ledger/entries")
def list_journal_entries(
    entry_type: str | None = Query(default=None),
    from_date: IsoDateStr | None = Query(default=None),
    to_date: IsoDateStr | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot access ledger entries")

    clauses = ["house_id = 'default'", "is_posted = 1"]
    params: list[Any] = []
    if entry_type is not None:
        clauses.append("entry_type = ?")
        params.append(entry_type)
    if from_date is not None:
        clauses.append("effective_date >= ?")
        params.append(from_date)
    if to_date is not None:
        clauses.append("effective_date <= ?")
        params.append(to_date)

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"SELECT id, effective_date FROM journal_entries WHERE {where_sql} ORDER BY entry_number DESC;",
        tuple(params),
    ).fetchall()

    if identity.role == "former_tenant":
        windows = get_former_tenant_occupancy_windows(conn, identity.resident_id)
        filtered: list[sqlite3.Row] = []
        for r in rows:
            if date_range_overlaps_occupancy(
                windows, str(r["effective_date"]), str(r["effective_date"])
            ):
                filtered.append(r)
            else:
                has_line = conn.execute(
                    "SELECT 1 FROM ledger_lines WHERE journal_entry_id = ? AND resident_id = ? LIMIT 1;",
                    (str(r["id"]), identity.resident_id),
                ).fetchone()
                if has_line is not None:
                    filtered.append(r)
        rows = filtered

    total = len(rows)
    sliced = rows[offset : offset + limit]
    return {
        "total": total,
        "items": [_load_journal_entry_dto(conn, str(r["id"])) for r in sliced],
    }


@router.post("/api/v1/ledger/entries/{entry_id}/reverse", status_code=201)
def reverse_journal_entry(
    entry_id: str,
    body: ReverseEntryRequestDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    ledger = _get_ledger_service(registry)
    try:
        rev_id = ledger.reverse_entry(
            conn,
            entry_id=entry_id,
            actor_user_id=identity.ha_user_id or identity.resident_id,
            auth_channel=identity.auth_channel,
            memo=body.memo,
        )
    except LedgerError as exc:
        raise ApiError(exc.status_code, exc.code, exc.message) from exc
    return _load_journal_entry_dto(conn, rev_id)


@router.get("/api/v1/ledger/simplify-debts")
def simplify_household_debts(
    mode: SettlementMode | None = Query(default=None),
    algorithm: SimplificationAlgorithm = Query(default="greedy_max_heap"),
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    hs = conn.execute(
        """
        SELECT default_currency, settlement_mode, house_name,
               house_payid_type, house_payid_value, house_bsb, house_account_number
        FROM house_settings WHERE house_id = 'default';
        """
    ).fetchone()
    currency = str(hs["default_currency"]) if hs else "AUD"
    eff_mode: SettlementMode = mode or (hs["settlement_mode"] if hs else "house_pool")

    op_bals = compute_operational_balances_for_simplification(conn, house_id="default")
    transfers = simplify_debts(op_bals, mode=eff_mode, algorithm=algorithm)

    res_rows = conn.execute(
        "SELECT id, display_name, payid_type, payid_value FROM residents WHERE house_id = 'default';"
    ).fetchall()
    res_map = {str(r["id"]): r for r in res_rows}

    transfers_out: list[dict[str, Any]] = []
    for tr in transfers:
        dest: dict[str, Any] | None = None
        if tr.to_target_type == "HOUSE_POOL" and hs is not None:
            dest = {
                "payee_display_name": str(hs["house_name"]),
                "payid_type": hs["house_payid_type"],
                "payid_value": hs["house_payid_value"],
                "bsb": hs["house_bsb"],
                "account_number": hs["house_account_number"],
                "qr_text": None,
            }
        elif tr.to_target_type == "RESIDENT" and tr.to_target_id in res_map:
            rr = res_map[tr.to_target_id]
            dest = {
                "payee_display_name": str(rr["display_name"]),
                "payid_type": rr["payid_type"],
                "payid_value": rr["payid_value"],
                "bsb": None,
                "account_number": None,
                "qr_text": None,
            }
        transfers_out.append(
            {
                "from_resident_id": tr.from_resident_id,
                "to_target_type": tr.to_target_type,
                "to_target_id": tr.to_target_id,
                "amount_cents": tr.amount_cents,
                "recommended_osko_memo": tr.recommended_osko_memo,
                "payment_destination": dest,
            }
        )

    return {
        "mode": eff_mode,
        "currency": currency,
        "transfers": transfers_out,
    }


def _row_to_payment_response(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "payment_id": str(row["id"]),
        "payment_type": str(row["payment_type"]),
        "status": str(row["status"]),
        "amount_cents": int(row["amount_cents"]),
        "currency": str(row["currency"]),
        "resident_id": row["resident_id"],
        "counterparty_resident_id": row["counterparty_resident_id"],
        "bill_ids": json.loads(str(row["bill_ids_json"] or "[]")),
        "osko_reference": row["osko_reference"],
        "effective_date": str(row["effective_date"]),
        "journal_entry_id": row["journal_entry_id"],
        "rejection_reason": row["rejection_reason"],
    }


def _post_claim_journal(
    conn: sqlite3.Connection,
    ledger: LedgerService,
    *,
    claim_row: sqlite3.Row,
    actor_user_id: str,
    auth_channel: str,
) -> str:
    ptype = str(claim_row["payment_type"])
    amount_cents = int(claim_row["amount_cents"])
    currency = str(claim_row["currency"])
    eff_date = str(claim_row["effective_date"])
    bill_ids: list[str] = json.loads(str(claim_row["bill_ids_json"] or "[]"))
    osko = claim_row["osko_reference"] or ""
    claim_id = str(claim_row["id"])

    if ptype == "resident_inflow":
        rid = str(claim_row["resident_id"] or claim_row["created_by_resident_id"])
        return ledger.post_payment_inflow(
            conn,
            resident_id=rid,
            amount_cents=amount_cents,
            currency=currency,
            effective_date=eff_date,
            actor_user_id=actor_user_id,
            auth_channel=auth_channel,
            bill_id=bill_ids[0] if bill_ids else None,
            bill_ids=bill_ids,
            memo=osko or f"Payment claim {claim_id}",
            idempotency_key=f"claim:{claim_id}",
            in_existing_transaction=True,
        )

    if ptype == "peer_settlement":
        from_rid = str(claim_row["resident_id"])
        to_rid = str(claim_row["counterparty_resident_id"])
        return ledger.post_peer_settlement(
            conn,
            from_resident_id=from_rid,
            to_resident_id=to_rid,
            amount_cents=amount_cents,
            currency=currency,
            effective_date=eff_date,
            actor_user_id=actor_user_id,
            auth_channel=auth_channel,
            memo=osko or f"Peer claim {claim_id}",
            idempotency_key=f"claim:{claim_id}",
            in_existing_transaction=True,
        )

    # vendor_payment
    if bill_ids:
        b_row = conn.execute("SELECT vendor_id FROM bills WHERE id = ?;", (bill_ids[0],)).fetchone()
        vendor_id = str(b_row["vendor_id"]) if (b_row and b_row["vendor_id"]) else "unknown_vendor"
        if b_row is not None and b_row["vendor_id"] is not None:
            return ledger.post_vendor_payment(
                conn,
                vendor_id=vendor_id,
                bill_id=bill_ids[0],
                amount_cents=amount_cents,
                currency=currency,
                effective_date=eff_date,
                actor_user_id=actor_user_id,
                auth_channel=auth_channel,
                memo=osko or f"Vendor payment claim {claim_id}",
                idempotency_key=f"claim:{claim_id}",
                in_existing_transaction=True,
            )

    # Generic vendor payable clearing if no linked bill_id/vendor_id
    return ledger._post_entry_in_tx(
        conn,
        house_id="default",
        entry_type="VENDOR_PAYMENT",
        currency=currency,
        effective_date=eff_date,
        created_by_ha_user_id=actor_user_id,
        auth_channel=auth_channel,
        memo=osko or f"Vendor payment claim {claim_id}",
        idempotency_key=f"claim:{claim_id}",
        lines=[
            LedgerLineInput(
                account_code=ACCT_VENDOR_PAYABLES,
                debit_cents=amount_cents,
                memo=osko or "Vendor payment",
            ),
            LedgerLineInput(
                account_code=ACCT_HOUSE_BANK,
                credit_cents=amount_cents,
                memo=osko or "House bank vendor payment",
            ),
        ],
        bill_id=bill_ids[0] if bill_ids else None,
        audit_action="payment.vendor_posted",
    )


@router.get("/api/v1/payments")
def list_payments(
    status: str | None = Query(default=None, pattern="^(PENDING_CONFIRMATION|CONFIRMED|REJECTED)$"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot access payment claims")

    clauses = ["house_id = 'default'"]
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if identity.role != "admin":
        clauses.append(
            "(created_by_resident_id = ? OR resident_id = ? OR counterparty_resident_id = ?)"
        )
        params.extend([identity.resident_id, identity.resident_id, identity.resident_id])

    where_sql = " AND ".join(clauses)
    total_row = conn.execute(
        f"SELECT COUNT(*) AS cnt FROM payment_claims WHERE {where_sql};",
        tuple(params),
    ).fetchone()
    total = int(total_row["cnt"]) if total_row else 0
    rows = conn.execute(
        f"""
        SELECT * FROM payment_claims
        WHERE {where_sql}
        ORDER BY effective_date DESC, created_at DESC
        LIMIT ? OFFSET ?;
        """,
        (*params, limit, offset),
    ).fetchall()
    return {"total": total, "items": [_row_to_payment_response(r) for r in rows]}


@router.post("/api/v1/payments", status_code=201)
def record_payment(
    body: RecordPaymentRequestDTO,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot record payments")
    if identity.role == "former_tenant" and body.payment_type == "vendor_payment":
        raise ApiError(403, "forbidden_role", "Former tenants cannot record vendor payments")

    eff_resident_id = body.resident_id
    if body.payment_type in ("resident_inflow", "peer_settlement") and not eff_resident_id:
        eff_resident_id = identity.resident_id

    if body.payment_type == "peer_settlement":
        if not eff_resident_id or not body.counterparty_resident_id:
            raise ApiError(
                400,
                "missing_counterparty",
                "peer_settlement requires resident_id and counterparty_resident_id",
            )
        if eff_resident_id == body.counterparty_resident_id:
            raise ApiError(
                400,
                "invalid_peer_settlement",
                "resident_id and counterparty_resident_id must differ",
            )

    claim_id = f"pay_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    is_admin = identity.role == "admin"

    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO payment_claims (
                id, house_id, payment_type, status, amount_cents, currency,
                resident_id, counterparty_resident_id, bill_ids_json, osko_reference,
                effective_date, proof_attachment_id, journal_entry_id,
                created_by_resident_id, confirmed_by_resident_id, confirmed_at,
                created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?);
            """,
            (
                claim_id,
                body.payment_type,
                "CONFIRMED" if is_admin else "PENDING_CONFIRMATION",
                body.amount_cents,
                body.currency,
                eff_resident_id,
                body.counterparty_resident_id,
                json.dumps(body.bill_ids),
                body.osko_reference,
                body.effective_date,
                body.proof_attachment_id,
                identity.resident_id,
                identity.resident_id if is_admin else None,
                now_iso if is_admin else None,
                now_iso,
                now_iso,
            ),
        )
        row = conn.execute("SELECT * FROM payment_claims WHERE id = ?;", (claim_id,)).fetchone()
        assert row is not None

        if is_admin:
            ledger = _get_ledger_service(registry)
            try:
                entry_id = _post_claim_journal(
                    conn,
                    ledger,
                    claim_row=row,
                    actor_user_id=identity.ha_user_id or identity.resident_id,
                    auth_channel=identity.auth_channel,
                )
            except LedgerError as exc:
                raise ApiError(exc.status_code, exc.code, exc.message) from exc
            conn.execute(
                "UPDATE payment_claims SET journal_entry_id = ?, updated_at = ? WHERE id = ?;",
                (entry_id, now_iso, claim_id),
            )
            row = conn.execute("SELECT * FROM payment_claims WHERE id = ?;", (claim_id,)).fetchone()
            assert row is not None
        else:
            with contextlib.suppress(VaultLockedError):
                audit.log_event(
                    conn,
                    actor_ha_user_id=identity.ha_user_id,
                    actor_resident_id=identity.resident_id,
                    actor_display_name=identity.display_name,
                    auth_channel=identity.auth_channel,
                    action="payment.claim_submitted",
                    entity_type="payment_claim",
                    entity_id=claim_id,
                    diff={"payment_type": body.payment_type, "amount_cents": body.amount_cents},
                    in_existing_transaction=True,
                )

    return _row_to_payment_response(row)


@router.post("/api/v1/payments/{payment_id}/confirm")
def confirm_payment(
    payment_id: str,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        row = conn.execute("SELECT * FROM payment_claims WHERE id = ?;", (payment_id,)).fetchone()
        if row is None:
            raise ApiError(404, "payment_not_found", f"Payment claim {payment_id!r} not found")
        if str(row["status"]) != "PENDING_CONFIRMATION":
            raise ApiError(
                409,
                "payment_not_pending",
                f"Payment claim {payment_id!r} is in status {row['status']!r}",
            )

        ledger = _get_ledger_service(registry)
        try:
            entry_id = _post_claim_journal(
                conn,
                ledger,
                claim_row=row,
                actor_user_id=identity.ha_user_id or identity.resident_id,
                auth_channel=identity.auth_channel,
            )
        except LedgerError as exc:
            raise ApiError(exc.status_code, exc.code, exc.message) from exc

        conn.execute(
            """
            UPDATE payment_claims
               SET status = 'CONFIRMED',
                   journal_entry_id = ?,
                   confirmed_by_resident_id = ?,
                   confirmed_at = ?,
                   updated_at = ?
             WHERE id = ?;
            """,
            (entry_id, identity.resident_id, now_iso, now_iso, payment_id),
        )
        updated = conn.execute(
            "SELECT * FROM payment_claims WHERE id = ?;", (payment_id,)
        ).fetchone()
        assert updated is not None
    return _row_to_payment_response(updated)


@router.post("/api/v1/payments/{payment_id}/reject")
def reject_payment(
    payment_id: str,
    body: RejectPaymentRequestDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        row = conn.execute("SELECT * FROM payment_claims WHERE id = ?;", (payment_id,)).fetchone()
        if row is None:
            raise ApiError(404, "payment_not_found", f"Payment claim {payment_id!r} not found")
        if str(row["status"]) != "PENDING_CONFIRMATION":
            raise ApiError(
                409,
                "payment_not_pending",
                f"Payment claim {payment_id!r} is in status {row['status']!r}",
            )
        conn.execute(
            """
            UPDATE payment_claims
               SET status = 'REJECTED', rejection_reason = ?, updated_at = ?
             WHERE id = ?;
            """,
            (body.rejection_reason, now_iso, payment_id),
        )
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="payment.claim_rejected",
                entity_type="payment_claim",
                entity_id=payment_id,
                diff={"rejection_reason": body.rejection_reason},
                in_existing_transaction=True,
            )
        updated = conn.execute(
            "SELECT * FROM payment_claims WHERE id = ?;", (payment_id,)
        ).fetchone()
        assert updated is not None
    return _row_to_payment_response(updated)


@router.get("/api/v1/kitty")
def get_kitty_summary(
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    hs = conn.execute(
        """
        SELECT default_currency, kitty_low_threshold_cents, kitty_move_out_policy
        FROM house_settings WHERE house_id = 'default';
        """
    ).fetchone()
    currency = str(hs["default_currency"]) if hs else "AUD"
    low_thresh = int(hs["kitty_low_threshold_cents"]) if hs else 2000
    move_out_policy = str(hs["kitty_move_out_policy"]) if hs else "non_refundable_pool"

    ledger = _get_ledger_service(registry)
    cash_bal = ledger.get_account_balance(
        conn, house_id="default", account_code=ACCT_HOUSE_KITTY_CASH, normal_balance="DEBIT"
    )
    reserve_bal = ledger.get_account_balance(
        conn, house_id="default", account_code=ACCT_HOUSE_KITTY_RESERVE, normal_balance="CREDIT"
    )
    return {
        "currency": currency,
        "cash_balance_cents": cash_bal,
        "reserve_equity_cents": reserve_bal,
        "low_threshold_cents": low_thresh,
        "is_low": reserve_bal < low_thresh,
        "move_out_policy": move_out_policy,
    }


@router.post("/api/v1/kitty/contributions", status_code=201)
def post_kitty_contribution(
    body: KittyContributionRequestDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    hs = conn.execute(
        "SELECT default_currency FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    currency = str(hs["default_currency"]) if hs else "AUD"
    ledger = _get_ledger_service(registry)
    try:
        entry_id = ledger.post_kitty_contribution(
            conn,
            per_resident_cents=body.per_resident_cents,
            resident_ids=body.resident_ids,
            currency=currency,
            effective_date=body.effective_date,
            actor_user_id=identity.ha_user_id or identity.resident_id,
            auth_channel=identity.auth_channel,
            memo=body.memo,
        )
    except LedgerError as exc:
        raise ApiError(exc.status_code, exc.code, exc.message) from exc
    return _load_journal_entry_dto(conn, entry_id)


@router.post("/api/v1/kitty/spend", status_code=201)
def post_kitty_spend(
    body: KittySpendRequestDTO,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    hs = conn.execute(
        "SELECT default_currency FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    currency = str(hs["default_currency"]) if hs else "AUD"
    ledger = _get_ledger_service(registry)
    paid_by = body.paid_by_resident_id or (
        identity.resident_id if body.funded_from == "resident_reimbursement" else None
    )
    try:
        entry_id = ledger.post_kitty_spend(
            conn,
            amount_cents=body.amount_cents,
            currency=currency,
            description=body.description,
            funded_from=body.funded_from,
            paid_by_resident_id=paid_by,
            actor_user_id=identity.ha_user_id or identity.resident_id,
            auth_channel=identity.auth_channel,
        )
    except LedgerError as exc:
        raise ApiError(exc.status_code, exc.code, exc.message) from exc
    return _load_journal_entry_dto(conn, entry_id)
