"""Fail-closed MIXED_PERSONAL privacy quarantine, 3-path promotion & split-debit isolation."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sharehouse.schemas.banking import BankTransactionEvent
from sharehouse.schemas.common import RbacRole
from sharehouse.security.audit import AuditLogger
from sharehouse.security.vault import VaultLockedError


class QuarantineError(Exception):
    """Base error for quarantine/RBAC/state-conflict operations."""

    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def row_to_bank_event(
    row: sqlite3.Row | Mapping[str, Any],
    *,
    strip_mixed: bool = False,
) -> BankTransactionEvent:
    """Convert a SQLite bank_transactions row to canonical BankTransactionEvent DTO."""
    email_auth: dict[str, Any] | None = None
    raw_email_auth = row["email_auth_json"]
    if raw_email_auth:
        parsed_ea = json.loads(str(raw_email_auth))
        if isinstance(parsed_ea, dict):
            email_auth = parsed_ea

    source_metadata: dict[str, Any] | None = None
    if not strip_mixed and row["source_metadata_json"]:
        parsed_sm = json.loads(str(row["source_metadata_json"]))
        if isinstance(parsed_sm, dict):
            source_metadata = parsed_sm

    return BankTransactionEvent(
        schema_version=str(row["schema_version"]),
        event_id=str(row["event_id"]),
        external_tx_id=row["external_tx_id"],
        dedup_hash=str(row["dedup_hash"]),
        source_adapter=row["source_adapter"],
        trust_level=row["trust_level"],
        status=row["status"],
        account_id=str(row["account_id"]),
        direction=row["direction"],
        amount_cents=int(row["amount_cents"]),
        currency=str(row["currency"]),
        occurred_at=str(row["occurred_at"]),
        settled_at=row["settled_at"],
        running_balance_cents=None if strip_mixed else row["running_balance_cents"],
        counterparty_name=row["counterparty_name"],
        description=str(row["description"]),
        payment_rail=row["payment_rail"],
        bpay_biller_code=row["bpay_biller_code"],
        bpay_crn=row["bpay_crn"],
        osko_reference=row["osko_reference"],
        visibility_scope=row["visibility_scope"],
        payid_hint=row["payid_hint"],
        raw_text=None if strip_mixed else row["raw_text"],
        occurrence_index=int(row["occurrence_index"]),
        email_auth=email_auth,
        upgraded_from_event_id=row["upgraded_from_event_id"],
        source_metadata=source_metadata,
    )


def _best_effort_audit(
    audit: AuditLogger | None,
    conn: sqlite3.Connection,
    *,
    actor_ha_user_id: str | None,
    actor_resident_id: str,
    actor_display_name: str,
    auth_channel: str,
    action: str,
    entity_type: str,
    entity_id: str,
    diff: dict[str, Any],
    in_existing_transaction: bool = True,
) -> None:
    if audit is None:
        return
    with contextlib.suppress(VaultLockedError):
        audit.log_event(
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=actor_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,  # type: ignore[arg-type]
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            diff=diff,
            in_existing_transaction=in_existing_transaction,
        )


def list_shared_transactions(
    conn: sqlite3.Connection,
    *,
    caller_resident_id: str,
    caller_role: RbacRole,
    account_id: str | None = None,
    status: str | None = None,
    direction: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[int, list[BankTransactionEvent]]:
    """Repository query enforcing WHERE visibility_scope = 'SHARED_HOUSE' for non-owners
    and stripping running_balance_cents, raw_text, and source_metadata on MIXED_PERSONAL accounts.
    """
    clauses: list[str] = ["bt.visibility_scope = 'SHARED_HOUSE'"]
    params: list[Any] = []

    if account_id is not None:
        clauses.append("bt.account_id = ?")
        params.append(account_id)
    if status is not None:
        clauses.append("bt.status = ?")
        params.append(status)
    if direction is not None:
        clauses.append("bt.direction = ?")
        params.append(direction)

    where_sql = " AND ".join(clauses)
    total_row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE {where_sql};
        """,
        tuple(params),
    ).fetchone()
    total = int(total_row["cnt"]) if total_row is not None else 0

    rows = conn.execute(
        f"""
        SELECT bt.*, ba.account_mode, bc.connection_owner_id
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE {where_sql}
        ORDER BY bt.occurred_at DESC, bt.event_id ASC
        LIMIT ? OFFSET ?;
        """,
        (*params, limit, offset),
    ).fetchall()

    items: list[BankTransactionEvent] = []
    for r in rows:
        is_owner_admin = (
            caller_role == "admin" and str(r["connection_owner_id"]) == caller_resident_id
        )
        is_mixed = str(r["account_mode"]) == "MIXED_PERSONAL"
        items.append(row_to_bank_event(r, strip_mixed=(is_mixed and not is_owner_admin)))

    return total, items


def list_quarantined_transactions(
    conn: sqlite3.Connection,
    *,
    caller_resident_id: str,
    caller_role: RbacRole,
    account_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
    audit: AuditLogger | None = None,
    actor_ha_user_id: str | None = None,
    actor_display_name: str = "admin",
    auth_channel: str = "ingress",
) -> tuple[int, list[BankTransactionEvent]]:
    """List PRIVATE_QUARANTINE transactions strictly for connection owner admin."""
    if caller_role != "admin":
        raise QuarantineError(
            403,
            "forbidden_role",
            "Only the connection-owner admin may inspect PRIVATE_QUARANTINE transactions",
        )

    if account_id is not None:
        acct_row = conn.execute(
            """
            SELECT bc.connection_owner_id
            FROM bank_accounts ba
            JOIN bank_connections bc ON bc.id = ba.bank_connection_id
            WHERE ba.id = ?;
            """,
            (account_id,),
        ).fetchone()
        if acct_row is not None and str(acct_row["connection_owner_id"]) != caller_resident_id:
            raise QuarantineError(
                403,
                "not_connection_owner",
                "Only the bank connection owner may view quarantined transactions for this account",
            )

    clauses = [
        "bt.visibility_scope = 'PRIVATE_QUARANTINE'",
        "bc.connection_owner_id = ?",
        "bt.reconciliation_status NOT IN ('DISMISSED_PRIVATE', 'SUPERSEDED_NOOP')",
    ]
    params: list[Any] = [caller_resident_id]
    if account_id is not None:
        clauses.append("bt.account_id = ?")
        params.append(account_id)

    where_sql = " AND ".join(clauses)
    total_row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE {where_sql};
        """,
        tuple(params),
    ).fetchone()
    total = int(total_row["cnt"]) if total_row is not None else 0

    rows = conn.execute(
        f"""
        SELECT bt.*
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE {where_sql}
        ORDER BY bt.occurred_at DESC, bt.event_id ASC
        LIMIT ? OFFSET ?;
        """,
        (*params, limit, offset),
    ).fetchall()

    _best_effort_audit(
        audit,
        conn,
        actor_ha_user_id=actor_ha_user_id,
        actor_resident_id=caller_resident_id,
        actor_display_name=actor_display_name,
        auth_channel=auth_channel,
        action="bank.tx_quarantine_viewed",
        entity_type="bank_quarantine",
        entity_id=account_id or "all",
        diff={"returned_count": len(rows)},
        in_existing_transaction=False,
    )

    return total, [row_to_bank_event(r, strip_mixed=False) for r in rows]


def _require_owner_admin_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    caller_resident_id: str,
    caller_role: RbacRole,
) -> sqlite3.Row:
    if caller_role != "admin":
        raise QuarantineError(
            403,
            "forbidden_role",
            "Only the connection-owner admin may manage quarantined transactions",
        )
    row: sqlite3.Row | None = conn.execute(
        """
        SELECT bt.*, ba.account_mode, bc.connection_owner_id
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE bt.event_id = ?;
        """,
        (event_id,),
    ).fetchone()
    if row is None:
        raise QuarantineError(404, "transaction_not_found", f"Transaction {event_id!r} not found")
    if str(row["connection_owner_id"]) != caller_resident_id:
        raise QuarantineError(
            403,
            "not_connection_owner",
            "Caller is not the owner of this bank connection",
        )
    return row


def promote_quarantined_transaction(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    caller_resident_id: str,
    caller_role: RbacRole,
    reconcile_bill_ids: Sequence[str] | None = None,
    resident_id: str | None = None,
    memo: str | None = None,
    splits: Sequence[Mapping[str, Any]] | None = None,
    audit: AuditLogger | None = None,
    actor_ha_user_id: str | None = None,
    actor_display_name: str = "admin",
    auth_channel: str = "ingress",
) -> BankTransactionEvent:
    """Promote an authoritative PRIVATE_QUARANTINE event (or partial splits) to SHARED_HOUSE."""
    row = _require_owner_admin_event(
        conn,
        event_id=event_id,
        caller_resident_id=caller_resident_id,
        caller_role=caller_role,
    )

    trust_level = str(row["trust_level"])
    account_mode = str(row["account_mode"])

    if trust_level in {"unverified_quarantine", "tentative_push"}:
        raise QuarantineError(
            409,
            "unverified_or_tentative_promotion_forbidden",
            f"Cannot promote {trust_level} transaction; wait for authoritative API/file upgrade",
        )

    if trust_level == "verified_dkim_email" and account_mode == "MIXED_PERSONAL":
        confirmed_link = conn.execute(
            """
            SELECT 1 FROM reconciliation_links
            WHERE bank_tx_event_id = ? AND match_status = 'CONFIRMED'
            LIMIT 1;
            """,
            (event_id,),
        ).fetchone()
        if confirmed_link is None:
            raise QuarantineError(
                409,
                "mixed_personal_dkim_quarantine_locked",
                "Unconfirmed verified_dkim_email on MIXED_PERSONAL account cannot be promoted "
                "until upgraded or confirmed via reconciliation",
            )

    now_iso = _utc_now_iso()
    parent_amount = int(row["amount_cents"])

    if splits:
        if trust_level not in {"authoritative_api", "authoritative_file"}:
            raise QuarantineError(
                409,
                "split_requires_authoritative_parent",
                "Partial split promotion requires an authoritative_api or authoritative_file parent",
            )
        total_split = sum(int(s["amount_cents"]) for s in splits)
        if total_split <= 0 or total_split > parent_amount:
            raise QuarantineError(
                400,
                "split_amount_exceeds_parent",
                "Sum of split amounts must be > 0 and <= parent transaction amount_cents",
            )
        existing_row = conn.execute(
            "SELECT COALESCE(SUM(amount_cents), 0) AS s FROM bank_transaction_splits WHERE bank_tx_event_id = ?;",
            (event_id,),
        ).fetchone()
        existing_sum = int(existing_row["s"]) if existing_row is not None else 0
        if existing_sum + total_split > parent_amount:
            raise QuarantineError(
                409,
                "split_amount_exceeds_parent",
                "Cumulative split amounts exceed parent transaction amount_cents",
            )

        for sp in splits:
            conn.execute(
                """
                INSERT INTO bank_transaction_splits (
                    id, bank_tx_event_id, split_label, amount_cents,
                    visibility_scope, bill_id, resident_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    f"bts_{uuid.uuid4().hex}",
                    event_id,
                    str(sp["split_label"]),
                    int(sp["amount_cents"]),
                    str(sp["visibility_scope"]),
                    sp.get("bill_id"),
                    sp.get("resident_id"),
                    now_iso,
                ),
            )

        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=caller_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="bank.tx_split_promoted",
            entity_type="bank_transaction",
            entity_id=event_id,
            diff={
                "split_count": len(splits),
                "shared_amount_cents": sum(
                    int(s["amount_cents"])
                    for s in splits
                    if s["visibility_scope"] == "SHARED_HOUSE"
                ),
                "memo": memo,
            },
            in_existing_transaction=True,
        )
        updated = conn.execute(
            "SELECT * FROM bank_transactions WHERE event_id = ?;", (event_id,)
        ).fetchone()
        assert updated is not None
        return row_to_bank_event(updated, strip_mixed=False)

    # Full transaction promotion (Path 3 of 3-path allowlist)
    conn.execute(
        """
        UPDATE bank_transactions
           SET visibility_scope = 'SHARED_HOUSE',
               promoted_by_resident_id = ?,
               promoted_at = ?,
               updated_at = ?
         WHERE event_id = ?;
        """,
        (caller_resident_id, now_iso, now_iso, event_id),
    )

    if reconcile_bill_ids:
        for bill_id in reconcile_bill_ids:
            conn.execute(
                """
                INSERT INTO reconciliation_links (
                    id, bank_tx_event_id, link_type, bill_id, resident_id,
                    matched_amount_cents, match_confidence, match_status,
                    match_reason, created_at, updated_at
                ) VALUES (?, ?, 'BILL_SETTLEMENT', ?, ?, ?, 1.0, 'PROPOSED_HITL', ?, ?, ?);
                """,
                (
                    f"rl_{uuid.uuid4().hex}",
                    event_id,
                    str(bill_id),
                    resident_id,
                    parent_amount,
                    memo or "Owner promoted with bill hint",
                    now_iso,
                    now_iso,
                ),
            )

    _best_effort_audit(
        audit,
        conn,
        actor_ha_user_id=actor_ha_user_id,
        actor_resident_id=caller_resident_id,
        actor_display_name=actor_display_name,
        auth_channel=auth_channel,
        action="bank.tx_promoted_to_shared",
        entity_type="bank_transaction",
        entity_id=event_id,
        diff={
            "before": {"visibility_scope": str(row["visibility_scope"])},
            "after": {"visibility_scope": "SHARED_HOUSE"},
            "reconcile_bill_ids": list(reconcile_bill_ids or []),
            "resident_id": resident_id,
            "memo": memo,
        },
        in_existing_transaction=True,
    )

    updated_row = conn.execute(
        "SELECT * FROM bank_transactions WHERE event_id = ?;", (event_id,)
    ).fetchone()
    assert updated_row is not None
    return row_to_bank_event(updated_row, strip_mixed=False)


def dismiss_quarantined_transaction(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    caller_resident_id: str,
    caller_role: RbacRole,
    audit: AuditLogger | None = None,
    actor_ha_user_id: str | None = None,
    actor_display_name: str = "admin",
    auth_channel: str = "ingress",
) -> BankTransactionEvent:
    """Dismiss a personal transaction inside PRIVATE_QUARANTINE (owner admin only)."""
    row = _require_owner_admin_event(
        conn,
        event_id=event_id,
        caller_resident_id=caller_resident_id,
        caller_role=caller_role,
    )
    now_iso = _utc_now_iso()
    conn.execute(
        """
        UPDATE bank_transactions
           SET visibility_scope = 'PRIVATE_QUARANTINE',
               reconciliation_status = 'DISMISSED_PRIVATE',
               updated_at = ?
         WHERE event_id = ?;
        """,
        (now_iso, event_id),
    )

    _best_effort_audit(
        audit,
        conn,
        actor_ha_user_id=actor_ha_user_id,
        actor_resident_id=caller_resident_id,
        actor_display_name=actor_display_name,
        auth_channel=auth_channel,
        action="bank.tx_dismissed_private",
        entity_type="bank_transaction",
        entity_id=event_id,
        diff={
            "before": {"reconciliation_status": str(row["reconciliation_status"])},
            "after": {"reconciliation_status": "DISMISSED_PRIVATE"},
        },
        in_existing_transaction=True,
    )

    updated_row = conn.execute(
        "SELECT * FROM bank_transactions WHERE event_id = ?;", (event_id,)
    ).fetchone()
    assert updated_row is not None
    return row_to_bank_event(updated_row, strip_mixed=False)


def list_shared_splits(
    conn: sqlite3.Connection,
    *,
    bill_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List ONLY SHARED_HOUSE child splits, never exposing parent MIXED_PERSONAL totals."""
    clauses = ["visibility_scope = 'SHARED_HOUSE'"]
    params: list[Any] = []
    if bill_id is not None:
        clauses.append("bill_id = ?")
        params.append(bill_id)
    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT id, bank_tx_event_id, split_label, amount_cents, visibility_scope,
               bill_id, resident_id, created_at
        FROM bank_transaction_splits
        WHERE {where_sql}
        ORDER BY created_at DESC, id ASC
        LIMIT ? OFFSET ?;
        """,
        (*params, limit, offset),
    ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "bank_tx_event_id": str(r["bank_tx_event_id"]),
            "split_label": str(r["split_label"]),
            "amount_cents": int(r["amount_cents"]),
            "visibility_scope": str(r["visibility_scope"]),
            "bill_id": r["bill_id"],
            "resident_id": r["resident_id"],
            "created_at": str(r["created_at"]),
        }
        for r in rows
    ]


def list_event_splits(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    caller_resident_id: str,
    caller_role: RbacRole,
) -> list[dict[str, Any]]:
    """List child splits for an event; non-owners see ONLY SHARED_HOUSE splits."""
    parent = conn.execute(
        """
        SELECT bt.event_id, bc.connection_owner_id
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE bt.event_id = ?;
        """,
        (event_id,),
    ).fetchone()
    if parent is None:
        raise QuarantineError(404, "transaction_not_found", f"Transaction {event_id!r} not found")

    is_owner_admin = (
        caller_role == "admin" and str(parent["connection_owner_id"]) == caller_resident_id
    )
    if is_owner_admin:
        rows = conn.execute(
            """
            SELECT id, bank_tx_event_id, split_label, amount_cents, visibility_scope,
                   bill_id, resident_id, created_at
            FROM bank_transaction_splits
            WHERE bank_tx_event_id = ?
            ORDER BY created_at ASC, id ASC;
            """,
            (event_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT id, bank_tx_event_id, split_label, amount_cents, visibility_scope,
                   bill_id, resident_id, created_at
            FROM bank_transaction_splits
            WHERE bank_tx_event_id = ? AND visibility_scope = 'SHARED_HOUSE'
            ORDER BY created_at ASC, id ASC;
            """,
            (event_id,),
        ).fetchall()
        if not rows:
            # Fail-closed: do not leak existence of PRIVATE_QUARANTINE splits on mixed accounts
            return []

    return [
        {
            "id": str(r["id"]),
            "bank_tx_event_id": str(r["bank_tx_event_id"]),
            "split_label": str(r["split_label"]),
            "amount_cents": int(r["amount_cents"]),
            "visibility_scope": str(r["visibility_scope"]),
            "bill_id": r["bill_id"],
            "resident_id": r["resident_id"],
            "created_at": str(r["created_at"]),
        }
        for r in rows
    ]
