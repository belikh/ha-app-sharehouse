"""Unified BankTransactionEvent validation, persistence, rules auto-apply & upgrade orchestration."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sharehouse.banking.quarantine import row_to_bank_event
from sharehouse.banking.reconciler import reconcile_event
from sharehouse.banking.rules_engine import apply_rules_for_owner
from sharehouse.banking.upgrade_engine import run_cross_source_upgrade_pass
from sharehouse.contracts import ServiceRegistry
from sharehouse.schemas.banking import BankTransactionEvent
from sharehouse.security.audit import AuditLogger


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_initial_visibility(
    conn: sqlite3.Connection,
    event: BankTransactionEvent,
) -> tuple[str, str, str]:
    """Enforce fail-closed visibility_scope and return (visibility_scope, account_mode, owner_id)."""
    acct = conn.execute(
        """
        SELECT ba.account_mode, bc.connection_owner_id, bc.house_id
        FROM bank_accounts ba
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE ba.id = ?;
        """,
        (event.account_id,),
    ).fetchone()
    if acct is None:
        return "PRIVATE_QUARANTINE", "MIXED_PERSONAL", ""

    account_mode = str(acct["account_mode"])
    owner_id = str(acct["connection_owner_id"])

    if event.trust_level in {"unverified_quarantine", "tentative_push"}:
        return "PRIVATE_QUARANTINE", account_mode, owner_id
    if event.trust_level == "verified_dkim_email" and account_mode == "MIXED_PERSONAL":
        return "PRIVATE_QUARANTINE", account_mode, owner_id
    if account_mode == "MIXED_PERSONAL":
        return "PRIVATE_QUARANTINE", account_mode, owner_id
    return event.visibility_scope, account_mode, owner_id


def ingest_bank_events(
    conn: sqlite3.Connection,
    raw_events: Sequence[BankTransactionEvent | Mapping[str, Any]],
    *,
    house_timezone: str = "Australia/Sydney",
    registry: ServiceRegistry | None = None,
    audit: AuditLogger | None = None,
    auto_reconcile: bool = True,
) -> dict[str, Any]:
    """Validate, persist, upgrade, apply rules, and reconcile a batch of BankTransactionEvents.

    Caller must invoke inside an active transaction (e.g. begin_immediate) or SQLite connection.
    """
    now_iso = _utc_now_iso()
    imported_ids: list[str] = []
    duplicate_count = 0
    quarantined_count = 0
    upgraded_count = 0
    owner_ids_touched: set[str] = set()
    account_ids_touched: set[str] = set()

    for raw in raw_events:
        event = (
            raw
            if isinstance(raw, BankTransactionEvent)
            else BankTransactionEvent.model_validate(raw)
        )
        visibility_scope, account_mode, owner_id = _resolve_initial_visibility(conn, event)
        if visibility_scope != event.visibility_scope:
            event = event.model_copy(update={"visibility_scope": visibility_scope})

        # 1. Idempotency check on dedup_hash
        existing_hash = conn.execute(
            "SELECT event_id, status, amount_cents FROM bank_transactions WHERE dedup_hash = ?;",
            (event.dedup_hash,),
        ).fetchone()
        if existing_hash is not None:
            # Check HELD -> SETTLED / DELETED transition on same external_tx_id / dedup_hash
            prev_status = str(existing_hash["status"])
            existing_eid = str(existing_hash["event_id"])
            if prev_status == "HELD" and event.status == "SETTLED":
                conn.execute(
                    """
                    UPDATE bank_transactions
                       SET status = ?,
                           amount_cents = ?,
                           settled_at = ?,
                           running_balance_cents = COALESCE(?, running_balance_cents),
                           description = ?,
                           osko_reference = COALESCE(?, osko_reference),
                           updated_at = ?
                     WHERE event_id = ?;
                    """,
                    (
                        event.status,
                        event.amount_cents,
                        event.settled_at,
                        event.running_balance_cents,
                        event.description,
                        event.osko_reference,
                        now_iso,
                        existing_eid,
                    ),
                )
                imported_ids.append(existing_eid)
                account_ids_touched.add(event.account_id)
                if owner_id:
                    owner_ids_touched.add(owner_id)
                continue
            if prev_status in {"HELD", "SETTLED"} and event.status == "DELETED":
                conn.execute(
                    "UPDATE bank_transactions SET status = 'DELETED', updated_at = ? WHERE event_id = ?;",
                    (now_iso, existing_eid),
                )
                if prev_status == "HELD":
                    imported_ids.append(existing_eid)
                    account_ids_touched.add(event.account_id)
                    if owner_id:
                        owner_ids_touched.add(owner_id)
                else:
                    duplicate_count += 1
                continue
            duplicate_count += 1
            continue

        # 2. Check (source_adapter, account_id, external_tx_id) upsert for HELD -> SETTLED -> DELETED
        if event.external_tx_id is not None:
            existing_ext = conn.execute(
                """
                SELECT event_id, status FROM bank_transactions
                WHERE source_adapter = ? AND account_id = ? AND external_tx_id = ?;
                """,
                (event.source_adapter, event.account_id, event.external_tx_id),
            ).fetchone()
            if existing_ext is not None:
                existing_eid = str(existing_ext["event_id"])
                prev_ext_status = str(existing_ext["status"])
                if prev_ext_status == "HELD" and event.status == "SETTLED":
                    conn.execute(
                        """
                        UPDATE bank_transactions
                           SET status = ?,
                               amount_cents = ?,
                               settled_at = ?,
                               running_balance_cents = COALESCE(?, running_balance_cents),
                               description = ?,
                               osko_reference = COALESCE(?, osko_reference),
                               updated_at = ?
                         WHERE event_id = ?;
                        """,
                        (
                            event.status,
                            event.amount_cents,
                            event.settled_at,
                            event.running_balance_cents,
                            event.description,
                            event.osko_reference,
                            now_iso,
                            existing_eid,
                        ),
                    )
                    imported_ids.append(existing_eid)
                    account_ids_touched.add(event.account_id)
                    if owner_id:
                        owner_ids_touched.add(owner_id)
                    continue
                if prev_ext_status in {"HELD", "SETTLED"} and event.status == "DELETED":
                    conn.execute(
                        "UPDATE bank_transactions SET status = 'DELETED', updated_at = ? WHERE event_id = ?;",
                        (now_iso, existing_eid),
                    )
                    if prev_ext_status == "HELD":
                        imported_ids.append(existing_eid)
                        account_ids_touched.add(event.account_id)
                        if owner_id:
                            owner_ids_touched.add(owner_id)
                    else:
                        duplicate_count += 1
                    continue
                duplicate_count += 1
                continue

        email_auth_json = (
            event.email_auth.model_dump_json() if event.email_auth is not None else None
        )
        source_meta_json = (
            json.dumps(event.source_metadata, separators=(",", ":"), ensure_ascii=False)
            if event.source_metadata is not None
            else None
        )

        conn.execute(
            """
            INSERT INTO bank_transactions (
                event_id, schema_version, external_tx_id, dedup_hash,
                source_adapter, trust_level, status, account_id,
                direction, amount_cents, currency, occurred_at, settled_at,
                running_balance_cents, counterparty_name, description,
                payment_rail, bpay_biller_code, bpay_crn, osko_reference,
                visibility_scope, payid_hint, raw_text, occurrence_index,
                email_sender_domain, email_spf, email_dkim, email_dmarc, email_auth_json,
                upgraded_from_event_id, superseded_by_event_id, source_metadata_json,
                reconciliation_status, promoted_by_resident_id, promoted_at,
                created_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, NULL, ?, 'UNMATCHED', NULL, NULL, ?, ?
            );
            """,
            (
                event.event_id,
                event.schema_version,
                event.external_tx_id,
                event.dedup_hash,
                event.source_adapter,
                event.trust_level,
                event.status,
                event.account_id,
                event.direction,
                event.amount_cents,
                event.currency,
                event.occurred_at,
                event.settled_at,
                event.running_balance_cents,
                event.counterparty_name,
                event.description,
                event.payment_rail,
                event.bpay_biller_code,
                event.bpay_crn,
                event.osko_reference,
                event.visibility_scope,
                event.payid_hint,
                event.raw_text,
                event.occurrence_index,
                event.email_auth.sender_domain if event.email_auth else None,
                event.email_auth.spf if event.email_auth else None,
                event.email_auth.dkim if event.email_auth else None,
                event.email_auth.dmarc if event.email_auth else None,
                email_auth_json,
                event.upgraded_from_event_id,
                source_meta_json,
                now_iso,
                now_iso,
            ),
        )
        imported_ids.append(event.event_id)
        if event.visibility_scope == "PRIVATE_QUARANTINE":
            quarantined_count += 1
        account_ids_touched.add(event.account_id)
        if owner_id:
            owner_ids_touched.add(owner_id)

    # Run +/-72h / +/-3d cross-source upgrade engine per touched account
    for acct_id in sorted(account_ids_touched):
        upgrades, _ambig = run_cross_source_upgrade_pass(
            conn, account_id=acct_id, house_timezone=house_timezone, now_iso=now_iso
        )
        upgraded_count += len(upgrades)

    # Apply owner rules automatically on ingest
    for owner_id in sorted(owner_ids_touched):
        if imported_ids:
            apply_rules_for_owner(
                conn,
                owner_resident_id=owner_id,
                target_event_ids=imported_ids,
                now_iso=now_iso,
            )

    # Run reconciliation on newly imported/updated events
    if auto_reconcile:
        for eid in imported_ids:
            reconcile_event(conn, event_id=eid, registry=registry, audit=audit)

    return {
        "imported_count": len(imported_ids),
        "duplicate_count": duplicate_count,
        "quarantined_count": quarantined_count,
        "upgraded_count": upgraded_count,
        "imported_event_ids": imported_ids,
    }


def fetch_event_by_id(
    conn: sqlite3.Connection, event_id: str, *, strip_mixed: bool = False
) -> BankTransactionEvent | None:
    row = conn.execute(
        "SELECT * FROM bank_transactions WHERE event_id = ?;", (event_id,)
    ).fetchone()
    if row is None:
        return None
    return row_to_bank_event(row, strip_mixed=strip_mixed)
