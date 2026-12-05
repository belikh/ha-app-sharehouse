from __future__ import annotations

import copy
import re
import sqlite3
import time
from datetime import date
from pathlib import Path

import pytest

from conftest import (
    hamilton_split_with_cent_debt,
    insert_minimal_row,
    load_json,
    load_yaml,
    prorate_by_occupancy_days,
    validate_json_schema_batch,
)


pytestmark = pytest.mark.tier5


def _load_docs07_upgrade_fn(ws: Path):
    text = (ws / "docs/07-australian-banking-and-reconciliation.md").read_text(encoding="utf-8")
    m = re.search(
        r"```python\s*\n(from collections import defaultdict.*?return upgrades, ambiguous\s*)```",
        text,
        re.DOTALL,
    )
    assert m is not None, "Could not extract match_cross_source_upgrades block from docs/07"
    ns: dict = {}
    exec(m.group(1), ns)
    return ns["match_cross_source_upgrades"]


def test_tier5_bills_post_approval_immutability_and_rejected_lifecycle(
    sqlite_file_db: sqlite3.Connection,
) -> None:
    conn = sqlite_file_db

    insert_minimal_row(conn, "residents", {"id": "res_admin_1", "role": "admin", "display_name": "Sam"})

    # 1. Broken FAIL extraction can be dismissed as REJECTED without tripping approval CHECK
    insert_minimal_row(
        conn,
        "bills",
        {
            "id": "bill_rejected_1",
            "status": "REJECTED",
            "validation_status": "FAIL",
            "new_charges_cents": 10000,
            "previous_balance_cents": 0,
            "payments_received_cents": 0,
            "adjustments_credits_cents": 0,
            "total_amount_due_cents": 99999,
        },
    )
    # Terminal REJECTED bill cannot transition back to APPROVED
    with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_POSTED_BILL_EDIT_FORBIDDEN"):
        conn.execute("UPDATE bills SET status = 'APPROVED' WHERE id = 'bill_rejected_1'")

    # 2. Balanced APPROVED bill locks all financial & identity columns against UPDATE and DELETE
    insert_minimal_row(
        conn,
        "bills",
        {
            "id": "bill_approved_1",
            "status": "APPROVED",
            "validation_status": "PASS",
            "new_charges_cents": 24000,
            "previous_balance_cents": 0,
            "payments_received_cents": 0,
            "adjustments_credits_cents": 0,
            "personal_excluded_cents": 0,
            "total_amount_due_cents": 24000,
            "approved_by_resident_id": "res_admin_1",
        },
    )

    with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_POSTED_BILL_EDIT_FORBIDDEN"):
        conn.execute("UPDATE bills SET new_charges_cents = 30000, total_amount_due_cents = 30000 WHERE id = 'bill_approved_1'")

    with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_POSTED_BILL_EDIT_FORBIDDEN"):
        conn.execute("UPDATE bills SET vendor_name = 'Tampered Vendor' WHERE id = 'bill_approved_1'")

    with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_POSTED_BILL_DELETE_FORBIDDEN"):
        conn.execute("DELETE FROM bills WHERE id = 'bill_approved_1'")

    # Lifecycle status transitions (APPROVED -> DISPUTED -> APPROVED -> PARTIALLY_PAID -> PAID) remain allowed
    conn.execute("UPDATE bills SET status = 'DISPUTED' WHERE id = 'bill_approved_1'")
    conn.execute("UPDATE bills SET status = 'APPROVED' WHERE id = 'bill_approved_1'")
    conn.execute("UPDATE bills SET status = 'PARTIALLY_PAID' WHERE id = 'bill_approved_1'")
    conn.execute("UPDATE bills SET status = 'PAID' WHERE id = 'bill_approved_1'")
    row = conn.execute("SELECT status FROM bills WHERE id = 'bill_approved_1'").fetchone()
    assert row[0] == "PAID"

    # GAP-01 (1): Backward status transitions & terminal state escapes are blocked
    for bad_target in ("DRAFT", "NEEDS_REVIEW", "REJECTED", "DISPUTED", "APPROVED"):
        with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_POSTED_BILL_EDIT_FORBIDDEN"):
            conn.execute("UPDATE bills SET status = ? WHERE id = 'bill_approved_1'", (bad_target,))

    insert_minimal_row(
        conn,
        "bills",
        {
            "id": "bill_approved_2",
            "status": "APPROVED",
            "validation_status": "PASS",
            "new_charges_cents": 10000,
            "previous_balance_cents": 0,
            "payments_received_cents": 0,
            "adjustments_credits_cents": 0,
            "personal_excluded_cents": 0,
            "total_amount_due_cents": 10000,
        },
    )
    for bad_back in ("DRAFT", "NEEDS_REVIEW", "REJECTED", "PAID_ZERO"):
        with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_POSTED_BILL_EDIT_FORBIDDEN"):
            conn.execute("UPDATE bills SET status = ? WHERE id = 'bill_approved_2'", (bad_back,))

    # PAID_ZERO -> VOIDED_AMENDED allowed, then VOIDED_AMENDED locked
    insert_minimal_row(
        conn,
        "bills",
        {
            "id": "bill_zero_1",
            "status": "PAID_ZERO",
            "validation_status": "PASS",
            "new_charges_cents": 0,
            "previous_balance_cents": 0,
            "payments_received_cents": 0,
            "adjustments_credits_cents": 0,
            "personal_excluded_cents": 0,
            "total_amount_due_cents": 0,
        },
    )
    with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_POSTED_BILL_EDIT_FORBIDDEN"):
        conn.execute("UPDATE bills SET status = 'APPROVED' WHERE id = 'bill_zero_1'")
    conn.execute("UPDATE bills SET status = 'VOIDED_AMENDED' WHERE id = 'bill_zero_1'")
    with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_POSTED_BILL_EDIT_FORBIDDEN"):
        conn.execute("UPDATE bills SET status = 'APPROVED' WHERE id = 'bill_zero_1'")

    # GAP-01 (2): All 16 provenance/tax/supersedes columns locked after leaving DRAFT/NEEDS_REVIEW
    insert_minimal_row(conn, "vendor_profiles", {"id": "vp_imm_1"})
    insert_minimal_row(conn, "email_accounts", {"id": "ea_imm_1"})
    insert_minimal_row(conn, "ingested_emails", {"id": "ie_imm_1", "email_account_id": "ea_imm_1"})
    insert_minimal_row(conn, "bill_attachments", {"id": "ba_imm_1", "ingested_email_id": "ie_imm_1"})
    insert_minimal_row(conn, "recurring_schedules", {"id": "rs_imm_1"})
    for col, val in [
        ("extracted_payload_json", "{}"),
        ("anomalies_json", '["AMOUNT_SPIKE"]'),
        ("field_confidences_json", '{"new_charges_cents":0.5}'),
        ("source_metadata_json", '{"template_id":"x"}'),
        ("tax_rate_bps", 0),
        ("usage_quantity", 99.5),
        ("usage_unit", "kWh"),
        ("supersedes_bill_id", "bill_approved_1"),
        ("supersedes_invoice_number", "INV-FAKE"),
        ("extraction_tier", "manual"),
        ("confidence_score", 0.05),
        ("validation_status", "WARN"),
        ("primary_attachment_id", "ba_imm_1"),
        ("ingested_email_id", "ie_imm_1"),
        ("recurring_schedule_id", "rs_imm_1"),
        ("auto_approved", 1),
    ]:
        with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_POSTED_BILL_EDIT_FORBIDDEN"):
            conn.execute(f"UPDATE bills SET {col} = ? WHERE id = 'bill_approved_2'", (val,))

    # GAP-01 (3): trg_bills_no_replace blocks INSERT OR REPLACE even with recursive_triggers = OFF
    conn.execute("PRAGMA recursive_triggers = OFF")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="BILL_REPLACE_FORBIDDEN"):
            conn.execute(
                """
                INSERT OR REPLACE INTO bills (
                    id, vendor_name, category, currency, issue_date,
                    new_charges_cents, total_amount_due_cents,
                    extraction_tier, confidence_score, validation_status,
                    status, created_at, updated_at
                ) VALUES (
                    'bill_approved_2', 'Hacked', 'electricity', 'AUD', '2026-04-01',
                    1, 1, 'manual', 1.0, 'PASS',
                    'PAID', '2026-04-01T00:00:00Z', '2026-04-01T00:00:00Z'
                )
                """
            )
    finally:
        conn.execute("PRAGMA recursive_triggers = ON")


def test_tier5_poll_votes_ballot_type_triggers(
    sqlite_file_db: sqlite3.Connection,
) -> None:
    conn = sqlite_file_db

    insert_minimal_row(conn, "residents", {"id": "res_1", "role": "member"})
    insert_minimal_row(conn, "polls", {"id": "poll_anon", "ballot_type": "anonymous_ballot", "created_by_resident_id": "res_1"})
    insert_minimal_row(conn, "polls", {"id": "poll_named", "ballot_type": "named", "created_by_resident_id": "res_1"})

    # Anonymous ballot MUST reject resident_id IS NOT NULL
    with pytest.raises(sqlite3.IntegrityError, match="ANONYMOUS_BALLOT_MUST_OMIT_RESIDENT_ID"):
        insert_minimal_row(conn, "poll_votes", {"id": "pv_bad1", "poll_id": "poll_anon", "resident_id": "res_1"})

    insert_minimal_row(conn, "poll_votes", {"id": "pv_ok1", "poll_id": "poll_anon", "resident_id": None})

    # Named ballot MUST reject resident_id IS NULL
    with pytest.raises(sqlite3.IntegrityError, match="NAMED_BALLOT_REQUIRES_RESIDENT_ID"):
        insert_minimal_row(conn, "poll_votes", {"id": "pv_bad2", "poll_id": "poll_named", "resident_id": None})

    insert_minimal_row(conn, "poll_votes", {"id": "pv_ok2", "poll_id": "poll_named", "resident_id": "res_1"})

    with pytest.raises(sqlite3.IntegrityError, match="ANONYMOUS_BALLOT_MUST_OMIT_RESIDENT_ID"):
        conn.execute("UPDATE poll_votes SET resident_id = 'res_1' WHERE id = 'pv_ok1'")

    # GAP-02: polls.ballot_type cannot be mutated after votes exist
    with pytest.raises(sqlite3.IntegrityError, match="POLL_BALLOT_TYPE_LOCKED_AFTER_VOTE"):
        conn.execute("UPDATE polls SET ballot_type = 'named' WHERE id = 'poll_anon'")
    with pytest.raises(sqlite3.IntegrityError, match="POLL_BALLOT_TYPE_LOCKED_AFTER_VOTE"):
        conn.execute("UPDATE polls SET ballot_type = 'anonymous_ballot' WHERE id = 'poll_named'")


def test_tier5_bank_account_downgrade_and_reconciliation_status_triggers(
    sqlite_file_db: sqlite3.Connection,
) -> None:
    conn = sqlite_file_db

    insert_minimal_row(conn, "residents", {"id": "res_owner", "role": "admin"})
    insert_minimal_row(conn, "bank_connections", {"id": "bc_1", "connection_owner_id": "res_owner", "source_adapter": "email_alert"})
    insert_minimal_row(
        conn,
        "bank_accounts",
        {
            "id": "acct_ded",
            "bank_connection_id": "bc_1",
            "owner_resident_id": "res_owner",
            "account_mode": "DEDICATED_HOUSE",
        },
    )

    # Unconfirmed verified_dkim_email on DEDICATED_HOUSE can be SHARED_HOUSE
    insert_minimal_row(
        conn,
        "bank_transactions",
        {
            "event_id": "11111111-1111-4111-8111-111111111101",
            "dedup_hash": "a" * 64,
            "source_adapter": "email_alert",
            "trust_level": "verified_dkim_email",
            "status": "PENDING_TENTATIVE",
            "settled_at": None,
            "account_id": "acct_ded",
            "visibility_scope": "SHARED_HOUSE",
            "reconciliation_status": "UNMATCHED",
        },
    )

    # Confirmed verified_dkim_email backed by CONFIRMED reconciliation_link
    insert_minimal_row(
        conn,
        "bank_transactions",
        {
            "event_id": "11111111-1111-4111-8111-111111111102",
            "dedup_hash": "b" * 64,
            "source_adapter": "email_alert",
            "trust_level": "verified_dkim_email",
            "status": "PENDING_TENTATIVE",
            "settled_at": None,
            "account_id": "acct_ded",
            "visibility_scope": "SHARED_HOUSE",
            "reconciliation_status": "CONFIRMED",
        },
    )
    insert_minimal_row(
        conn,
        "reconciliation_links",
        {
            "id": "rl_1",
            "bank_tx_event_id": "11111111-1111-4111-8111-111111111102",
            "match_status": "CONFIRMED",
            "matched_amount_cents": 1000,
        },
    )

    # Downgrading acct_ded to MIXED_PERSONAL automatically re-quarantines unconfirmed row ONLY
    conn.execute("UPDATE bank_accounts SET account_mode = 'MIXED_PERSONAL' WHERE id = 'acct_ded'")
    scope_unconfirmed = conn.execute(
        "SELECT visibility_scope FROM bank_transactions WHERE event_id = '11111111-1111-4111-8111-111111111101'"
    ).fetchone()[0]
    scope_confirmed = conn.execute(
        "SELECT visibility_scope FROM bank_transactions WHERE event_id = '11111111-1111-4111-8111-111111111102'"
    ).fetchone()[0]
    assert scope_unconfirmed == "PRIVATE_QUARANTINE"
    assert scope_confirmed == "SHARED_HOUSE"

    # Attempting to clear reconciliation_status on a SHARED_HOUSE MIXED_PERSONAL DKIM row aborts!
    with pytest.raises(sqlite3.IntegrityError, match="MIXED_PERSONAL_DKIM_QUARANTINE_REQUIRED"):
        conn.execute(
            "UPDATE bank_transactions SET reconciliation_status = 'UNMATCHED' "
            "WHERE event_id = '11111111-1111-4111-8111-111111111102'"
        )

    # GAP-03: Reversing or deleting the backing CONFIRMED reconciliation_link re-quarantines row
    conn.execute("UPDATE reconciliation_links SET match_status = 'REVERSED' WHERE id = 'rl_1'")
    scope_rev, recon_rev = conn.execute(
        "SELECT visibility_scope, reconciliation_status FROM bank_transactions WHERE event_id = '11111111-1111-4111-8111-111111111102'"
    ).fetchone()
    assert scope_rev == "PRIVATE_QUARANTINE"
    assert recon_rev == "UNMATCHED"

    # Re-confirm and test DELETE trigger
    conn.execute("UPDATE reconciliation_links SET match_status = 'CONFIRMED' WHERE id = 'rl_1'")
    conn.execute(
        "UPDATE bank_transactions SET visibility_scope = 'SHARED_HOUSE', reconciliation_status = 'CONFIRMED' "
        "WHERE event_id = '11111111-1111-4111-8111-111111111102'"
    )
    conn.execute("DELETE FROM reconciliation_links WHERE id = 'rl_1'")
    scope_del, recon_del = conn.execute(
        "SELECT visibility_scope, reconciliation_status FROM bank_transactions WHERE event_id = '11111111-1111-4111-8111-111111111102'"
    ).fetchone()
    assert scope_del == "PRIVATE_QUARANTINE"
    assert recon_del == "UNMATCHED"


def test_tier5_reversal_null_guard_unique_email_and_fk_indexes(
    sqlite_file_db: sqlite3.Connection,
) -> None:
    conn = sqlite_file_db

    # 1. Case-insensitive unique resident email
    insert_minimal_row(conn, "residents", {"id": "res_a", "email": "Alice@Example.com"})
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(conn, "residents", {"id": "res_b", "email": "alice@example.com"})

    # 2. BILL_REVERSAL cannot have NULL reverses_entry_id
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(
            conn,
            "journal_entries",
            {"id": "je_bad_rev", "entry_type": "BILL_REVERSAL", "reverses_entry_id": None},
        )

    # 3. Dynamic check: ZERO ON DELETE CASCADE FK child columns across ALL tables lack a leading index
    all_tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    missing_cascade_indexes = []
    for tbl in all_tables:
        idxs = [r[1] for r in conn.execute(f"PRAGMA index_list({tbl})").fetchall()]
        lead_cols = set()
        for idx in idxs:
            cols = [c[2] for c in conn.execute(f"PRAGMA index_info({idx})").fetchall()]
            if cols:
                lead_cols.add(cols[0])
        for fk in conn.execute(f"PRAGMA foreign_key_list({tbl})").fetchall():
            if fk[6] == "CASCADE" and fk[3] not in lead_cols:
                missing_cascade_indexes.append(f"{tbl}.{fk[3]}")
    assert missing_cascade_indexes == [], f"ON DELETE CASCADE FKs missing leading index: {missing_cascade_indexes}"

    # 4. Leading non-partial index on bank_accounts(bank_connection_id) + 8 SET NULL attachment/bill FKs
    ba_idxs = conn.execute("PRAGMA index_list(bank_accounts)").fetchall()
    assert any(
        r[4] == 0 and [c[2] for c in conn.execute(f"PRAGMA index_info({r[1]})").fetchall()][:1] == ["bank_connection_id"]
        for r in ba_idxs
    ), "bank_accounts(bank_connection_id) requires a non-partial leading index"

    for tbl, col in [
        ("asset_service_logs", "linked_bill_id"),
        ("bills", "primary_attachment_id"),
        ("condition_reports", "photo_attachment_id"),
        ("consumable_purchases", "receipt_attachment_id"),
        ("household_assets", "receipt_attachment_id"),
        ("household_assets", "manual_attachment_id"),
        ("inspection_checklist_items", "photo_attachment_id"),
        ("meal_plans", "linked_bill_id"),
        ("payment_claims", "proof_attachment_id"),
    ]:
        idxs = [r[1] for r in conn.execute(f"PRAGMA index_list({tbl})").fetchall()]
        assert any(
            [c[2] for c in conn.execute(f"PRAGMA index_info({idx})").fetchall()][:1] == [col]
            for idx in idxs
        ), f"Missing leading FK index on {tbl}({col})"


def test_tier5_guest_expiry_triggers_splits_triggers_and_domain_checks(
    sqlite_file_db: sqlite3.Connection,
) -> None:
    conn = sqlite_file_db

    # SQL1: Guest default-expiry triggers populate +14 days UTC when expires_at IS NULL
    insert_minimal_row(conn, "residents", {"id": "res_guest_1", "role": "guest", "expires_at": None})
    exp1 = conn.execute("SELECT expires_at FROM residents WHERE id = 'res_guest_1'").fetchone()[0]
    assert exp1 is not None and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", exp1)

    insert_minimal_row(conn, "residents", {"id": "res_mem_to_guest", "role": "member", "expires_at": None})
    conn.execute("UPDATE residents SET role = 'guest', expires_at = NULL WHERE id = 'res_mem_to_guest'")
    exp2 = conn.execute("SELECT expires_at FROM residents WHERE id = 'res_mem_to_guest'").fetchone()[0]
    assert exp2 is not None and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", exp2)

    # GAP-CS-01: client_idempotency_keys enforces UNIQUE(resident_id, endpoint, idempotency_key)
    insert_minimal_row(
        conn,
        "client_idempotency_keys",
        {
            "id": "cik_1",
            "resident_id": "res_mem_to_guest",
            "endpoint": "/api/v1/consumables",
            "idempotency_key": "550e8400-e29b-41d4-a716-446655440000",
            "response_status": 201,
        },
    )
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(
            conn,
            "client_idempotency_keys",
            {
                "id": "cik_2",
                "resident_id": "res_mem_to_guest",
                "endpoint": "/api/v1/consumables",
                "idempotency_key": "550e8400-e29b-41d4-a716-446655440000",
                "response_status": 201,
            },
        )

    # GAP-CS-02: bank_transaction_splits authority & conservation triggers
    insert_minimal_row(conn, "residents", {"id": "res_split_adm", "role": "admin"})
    insert_minimal_row(conn, "bank_connections", {"id": "bc_split", "connection_owner_id": "res_split_adm", "source_adapter": "up_api"})
    insert_minimal_row(conn, "bank_accounts", {"id": "acct_split", "bank_connection_id": "bc_split", "owner_resident_id": "res_split_adm"})
    insert_minimal_row(
        conn,
        "bank_transactions",
        {
            "event_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
            "dedup_hash": "e" * 64,
            "source_adapter": "android_notification",
            "trust_level": "tentative_push",
            "status": "PENDING_TENTATIVE",
            "settled_at": None,
            "account_id": "acct_split",
            "amount_cents": 12000,
        },
    )
    with pytest.raises(sqlite3.IntegrityError, match="BANK_TX_SPLIT_REQUIRES_AUTHORITATIVE_PARENT"):
        insert_minimal_row(
            conn,
            "bank_transaction_splits",
            {"id": "bts_bad_parent", "bank_tx_event_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1", "amount_cents": 3500},
        )

    insert_minimal_row(
        conn,
        "bank_transactions",
        {
            "event_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2",
            "dedup_hash": "f" * 64,
            "source_adapter": "up_api",
            "trust_level": "authoritative_api",
            "status": "SETTLED",
            "account_id": "acct_split",
            "amount_cents": 12000,
        },
    )
    insert_minimal_row(
        conn,
        "bank_transaction_splits",
        {"id": "bts_1", "bank_tx_event_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2", "amount_cents": 3500, "visibility_scope": "SHARED_HOUSE"},
    )
    insert_minimal_row(
        conn,
        "bank_transaction_splits",
        {"id": "bts_2", "bank_tx_event_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2", "amount_cents": 8500, "visibility_scope": "PRIVATE_QUARANTINE"},
    )
    with pytest.raises(sqlite3.IntegrityError, match="BANK_TX_SPLIT_EXCEEDS_PARENT_AMOUNT"):
        insert_minimal_row(
            conn,
            "bank_transaction_splits",
            {"id": "bts_3", "bank_tx_event_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2", "amount_cents": 1},
        )
    with pytest.raises(sqlite3.IntegrityError, match="BANK_TX_SPLIT_EXCEEDS_PARENT_AMOUNT"):
        conn.execute("UPDATE bank_transaction_splits SET amount_cents = 3501 WHERE id = 'bts_1'")

    # GAP-04: Domain CHECK constraints
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(
            conn,
            "payment_claims",
            {
                "id": "pc_bad_peer",
                "payment_type": "peer_settlement",
                "resident_id": "res_split_adm",
                "counterparty_resident_id": "res_split_adm",
                "created_by_resident_id": "res_split_adm",
            },
        )
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(
            conn,
            "payment_claims",
            {
                "id": "pc_bad_conf",
                "status": "CONFIRMED",
                "confirmed_by_resident_id": None,
                "confirmed_at": None,
                "created_by_resident_id": "res_split_adm",
            },
        )
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(
            conn,
            "bank_transaction_rules",
            {
                "id": "btr_bad_amt",
                "owner_resident_id": "res_split_adm",
                "min_amount_cents": 5000,
                "max_amount_cents": 1000,
            },
        )
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(
            conn,
            "bank_transaction_rules",
            {
                "id": "btr_bad_vendor",
                "owner_resident_id": "res_split_adm",
                "action_type": "tag_vendor",
                "target_vendor_id": None,
            },
        )
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(
            conn,
            "bank_transaction_rules",
            {
                "id": "btr_bad_len",
                "owner_resident_id": "res_split_adm",
                "match_regex": "a" * 257,
            },
        )
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(conn, "consumables", {"id": "cons_bad_par", "min_stock_qty": 5.0, "par_level_qty": 2.0})
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(conn, "chores", {"id": "ch_bad_after", "schedule_type": "after_completion", "after_completion_days": None})
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(conn, "chores", {"id": "ch_bad_ha", "schedule_type": "ha_state_trigger", "ha_trigger_entity_id": None})
    with pytest.raises(sqlite3.IntegrityError):
        insert_minimal_row(conn, "household_assets", {"id": "ha_bad_owner", "ownership_scope": "PERSONAL_BORROWABLE", "owner_resident_id": None})


def test_tier5_new_ddl_tables_operational_inserts(sqlite_file_db: sqlite3.Connection) -> None:
    conn = sqlite_file_db
    insert_minimal_row(conn, "residents", {"id": "res_op_1", "role": "admin"})
    insert_minimal_row(conn, "recurring_schedules", {"id": "sched_1", "amount_cents": 150000})
    insert_minimal_row(conn, "payment_claims", {"id": "claim_1", "amount_cents": 5000, "created_by_resident_id": "res_op_1"})
    insert_minimal_row(conn, "pending_action_queue", {"id": "paq_1", "resident_id": "res_op_1"})
    insert_minimal_row(conn, "household_assets", {"id": "asset_1", "name": "Dyson V12"})
    insert_minimal_row(conn, "asset_service_logs", {"id": "asl_1", "asset_id": "asset_1"})
    insert_minimal_row(conn, "condition_reports", {"id": "cr_1", "reported_by_resident_id": "res_op_1"})
    insert_minimal_row(conn, "meal_plans", {"id": "meal_1", "cook_resident_id": "res_op_1"})
    insert_minimal_row(conn, "calendar_subscriptions", {"id": "csub_1", "resident_id": "res_op_1", "token_sha256": "d" * 64})
    insert_minimal_row(conn, "bank_transaction_rules", {"id": "brule_1", "owner_resident_id": "res_op_1"})
    insert_minimal_row(conn, "inspection_checklists", {"id": "chk_1", "created_by_resident_id": "res_op_1"})
    insert_minimal_row(conn, "inspection_checklist_items", {"id": "chki_1", "checklist_id": "chk_1"})


def test_tier5_aest_local_date_cross_source_upgrade_and_whitespace_sender_domain(
    workspace_root: Path,
) -> None:
    match_fn = _load_docs07_upgrade_fn(workspace_root)

    # Late-night AEST payment: 2026-04-01T14:30:00Z == 2026-04-02T00:30:00+10:00 (Australia/Brisbane)
    # 3 days later in local Sydney/Brisbane time is 2026-04-05 (delta_days == 3 -> MUST MATCH)
    tent_event = {
        "event_id": "22222222-2222-4222-8222-222222222201",
        "account_id": "acct_cba",
        "direction": "credit",
        "amount_cents": 25000,
        "currency": "AUD",
        "trust_level": "verified_dkim_email",
        "status": "PENDING_TENTATIVE",
        "occurred_at": "2026-04-01T14:30:00Z",
        "counterparty_name": "Alice Smith",
        "description": "SH-2026-04-RENT",
        "osko_reference": "SH-2026-04-RENT",
    }
    auth_csv_match = {
        "event_id": "33333333-3333-4333-8333-333333333301",
        "source_adapter": "csv_import",
        "account_id": "acct_cba",
        "direction": "credit",
        "amount_cents": 25000,
        "currency": "AUD",
        "trust_level": "authoritative_file",
        "status": "SETTLED",
        "occurred_at": "2026-04-05T00:00:00Z",
        "counterparty_name": "Alice Smith",
        "description": "SH-2026-04-RENT",
        "osko_reference": "SH-2026-04-RENT",
    }
    upgrades, ambig = match_fn([auth_csv_match], [tent_event], house_timezone="Australia/Brisbane")
    assert len(upgrades) == 1 and not ambig

    # 4 local days later (2026-04-06) MUST NOT match
    auth_csv_too_late = copy.deepcopy(auth_csv_match)
    auth_csv_too_late["occurred_at"] = "2026-04-06T00:00:00Z"
    upgrades_late, _ = match_fn([auth_csv_too_late], [tent_event], house_timezone="Australia/Brisbane")
    assert upgrades_late == []

    # Whitespace-only email_auth.sender_domain rejected by bank-transaction-event.schema.json
    bank_schema = load_json(workspace_root / "specs/bank-transaction-event.schema.json")
    bad_ev = {
        "schema_version": "1.0.0",
        "event_id": "44444444-4444-4444-8444-444444444401",
        "external_tx_id": None,
        "dedup_hash": "c" * 64,
        "source_adapter": "email_alert",
        "trust_level": "verified_dkim_email",
        "status": "PENDING_TENTATIVE",
        "account_id": "acct_1",
        "direction": "credit",
        "amount_cents": 1000,
        "currency": "AUD",
        "occurred_at": "2026-04-02T00:00:00Z",
        "settled_at": None,
        "running_balance_cents": None,
        "counterparty_name": "Alex",
        "description": "Transfer",
        "payment_rail": "npp_osko",
        "bpay_biller_code": None,
        "bpay_crn": None,
        "osko_reference": None,
        "visibility_scope": "PRIVATE_QUARANTINE",
        "email_auth": {
            "sender_domain": "   ",
            "spf": "pass",
            "dkim": "pass",
            "dmarc": "pass",
        },
    }
    errs = validate_json_schema_batch([bad_ev], bank_schema)
    assert errs[0], "Whitespace-only email_auth.sender_domain must be rejected"


def test_tier5_vendor_template_nbsp_and_payment_method_negations(workspace_root: Path) -> None:
    tpl = load_yaml(workspace_root / "specs/vendor-template-example.yaml")
    assert tpl["preprocessing"].get("normalize_nbsp") is True
    rules = tpl["fields"]["payment_method"]["ordered_rules"]
    compiled = [(re.compile(r["pattern"]), r["value"]) for r in rules]

    def classify(raw_text: str) -> str:
        norm = raw_text.replace("\u00a0", " ").replace("\u202f", " ")
        for pat, val in compiled:
            if pat.search(norm):
                return val
        return tpl["fields"]["payment_method"]["default"]

    assert classify("No\u00a0AutoPay\u00a0scheduled on this account") == "manual"
    assert classify("No  AutoPay scheduled on this account") == "manual"
    assert classify("No\u00a0\u00a0AutoPay scheduled on this account") == "manual"
    assert classify("No Direct Debit scheduled for this invoice") == "manual"
    assert classify("Never PayTo agreement on this bill") == "manual"
    assert classify("You are not enrolled in AutoPay scheduled payments") == "manual"
    assert classify("AutoPay is scheduled for 28 Apr 2026") == "autopay"
    assert classify("Direct\u00a0Debit\u00a0scheduled for 28 Apr 2026") == "direct_debit"
    assert classify("Direct Debit is scheduled for 10 May 2026") == "direct_debit"
    assert classify("PayTo\u00a0agreement active") == "payto"

    # Linear-time ReDoS safety benchmark at 100 KB across all template regexes
    adversarial_100kb = ("No   AutoPay   scheduled   Direct   Debit   " * 2400)[:102400]
    t0 = time.perf_counter()
    for pat, _ in compiled:
        pat.search(adversarial_100kb)
    for k, v in tpl["fields"].items():
        if isinstance(v, dict) and "regex" in v:
            re.compile(v["regex"]).search(adversarial_100kb)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5, f"Template regex execution exceeded linear bound: {elapsed:.3f}s"


def test_tier5_itemized_lines_personal_exclusion_fx_and_zero_occupant_leap_proration(
    workspace_root: Path, sqlite_file_db: sqlite3.Connection
) -> None:
    # 1. Schema supports itemized line items & optional fx_metadata; personal_excluded_cents works in SQLite
    bill_schema = load_json(workspace_root / "specs/bill-extraction.schema.json")
    payload = {
        "schema_version": "1.0.0",
        "vendor_name": "Woolworths",
        "category": "consumables",
        "currency": "USD",
        "issue_date": "2026-04-10",
        "due_date": "2026-04-10",
        "period_start": None,
        "period_end": None,
        "new_charges_cents": 10000,
        "previous_balance_cents": 0,
        "payments_received_cents": 0,
        "adjustments_credits_cents": 0,
        "tax_cents": 909,
        "total_amount_due_cents": 10000,
        "meter_read_type": "not_applicable",
        "payment_method": "manual",
        "extraction_tier": "manual",
        "confidence_score": 1.0,
        "validation_status": "PASS",
        "payment_refs": {},
        "utility_identifiers": None,
        "usage": None,
        "fx_metadata": {
            "base_currency": "AUD",
            "fx_numerator": 1538,
            "fx_denominator": 1000,
            "fx_source": "rba_reference",
            "fx_fee_cents": 0,
        },
        "line_items": [
            {
                "description": "Toilet Paper & Dish Soap",
                "charge_type": "other",
                "amount_cents": 5000,
                "allocation_mode": "house_split",
                "assigned_resident_ids": None,
            },
            {
                "description": "Coffee Beans (Alice & Bob)",
                "charge_type": "other",
                "amount_cents": 2500,
                "allocation_mode": "subset_split",
                "assigned_resident_ids": ["alice", "bob"],
            },
            {
                "description": "Personal Shampoo (Alex)",
                "charge_type": "other",
                "amount_cents": 2500,
                "allocation_mode": "personal_excluded",
                "assigned_resident_ids": ["alex"],
            },
        ],
    }
    errs = validate_json_schema_batch([payload], bill_schema)
    assert not errs[0], f"Unexpected schema error: {errs[0]}"

    conn = sqlite_file_db
    insert_minimal_row(
        conn,
        "bills",
        {
            "id": "bill_itemized",
            "status": "APPROVED",
            "validation_status": "PASS",
            "split_strategy": "itemized_lines",
            "currency": "USD",
            "base_currency": "AUD",
            "fx_numerator": 1538,
            "fx_denominator": 1000,
            "fx_source": "rba_reference",
            "new_charges_cents": 10000,
            "previous_balance_cents": 0,
            "payments_received_cents": 0,
            "adjustments_credits_cents": 0,
            "personal_excluded_cents": 2500,
            "total_amount_due_cents": 10000,
        },
    )
    principal, fx_micros = conn.execute(
        "SELECT splittable_principal_cents, fx_rate_micros FROM bills WHERE id = 'bill_itemized'"
    ).fetchone()
    assert principal == 7500
    assert fx_micros == 1538000

    # 2. Leap-day proration (2024-02-28..2024-03-01 == 3 inclusive days including 2024-02-29)
    occ = [
        ("alice", date(2024, 2, 28), date(2024, 3, 1)),
        ("bob", date(2024, 2, 29), date(2024, 3, 1)),
    ]
    shares = prorate_by_occupancy_days(300, date(2024, 2, 28), date(2024, 3, 1), 2, occ, "absorb_by_active")
    assert shares == {"alice": 200, "bob": 100}

    # 3. Total-period zero-occupant vacancy fallback (no ZeroDivisionError)
    shares_empty = prorate_by_occupancy_days(
        3000, date(2026, 4, 1), date(2026, 4, 30), 2, [], "absorb_by_active"
    )
    assert shares_empty == {"__house_fund__": 3000}

    # 4. Exact Hamilton integer conservation check
    alloc, _ = hamilton_split_with_cent_debt(7500, {"alice": 2, "bob": 1})
    assert alloc == {"alice": 5000, "bob": 2500}


def test_tier5_openapi_competitive_and_hardening_coverage(workspace_root: Path) -> None:
    spec = load_yaml(workspace_root / "specs/openapi.yaml")
    paths = spec["paths"]
    schemas = spec["components"]["schemas"]

    # Challenger A & Competitive-Superiority endpoint & schema parity
    for required_path in [
        "/api/v1/actions/pending",
        "/api/v1/actions/{action_id}/resolve",
        "/api/v1/recurring-schedules",
        "/api/v1/recurring-schedules/{schedule_id}",
        "/api/v1/recurring-schedules/{schedule_id}/run-now",
        "/api/v1/bills/{bill_id}/comments",
        "/api/v1/payments",
        "/api/v1/payments/{payment_id}/reject",
        "/api/v1/banking/cashflow-forecast",
        "/api/v1/banking/transactions/splits",
        "/api/v1/banking/transactions/{event_id}/splits",
        "/api/v1/banking/rules",
        "/api/v1/banking/rules/{rule_id}",
        "/api/v1/banking/rules/{rule_id}/dry-run",
        "/api/v1/banking/rules/apply",
        "/api/v1/consumables/{item_id}",
        "/api/v1/consumables/shopping-trip-ping",
        "/api/v1/consumables/{item_id}/consume",
        "/api/v1/consumables/scan-barcode",
        "/api/v1/chores/occurrences/{occurrence_id}/thank",
        "/api/v1/polls/{poll_id}/close",
        "/api/v1/calendar/feed.ics",
        "/api/v1/calendar/subscriptions",
        "/api/v1/calendar/subscriptions/{subscription_id}",
        "/api/v1/meals",
        "/api/v1/meals/{meal_id}",
        "/api/v1/meals/{meal_id}/push-ingredients",
        "/api/v1/assets",
        "/api/v1/assets/{asset_id}",
        "/api/v1/assets/{asset_id}/service-logs",
        "/api/v1/attachments",
        "/api/v1/attachments/{attachment_id}",
        "/api/v1/condition-reports",
        "/api/v1/inspection-checklists",
        "/api/v1/inspection-checklists/{checklist_id}/items/{item_id}/toggle",
        "/api/v1/house-rules/history",
        "/api/v1/exports/personal-budget",
        "/api/v1/exports/rent-receipts-packet",
        "/api/v1/system/export-archive",
        "/api/v1/system/import-archive",
    ]:
        assert required_path in paths, f"Missing OpenAPI path: {required_path}"

    assert "REJECTED" in schemas["BillStatus"]["enum"]
    assert "itemized_lines" in schemas["SplitStrategy"]["enum"]
    assert "bank_connection_id" in schemas["BankAccount"]["properties"]
    assert "connection_id" not in schemas["BankAccount"]["properties"]

    # Kill OA1-OA11 mutants & verify GAP-05 / GAP-CS-01..08 OpenAPI contracts
    assert "payment_destination" in schemas["DebtSimplificationResponse"]["properties"]["transfers"]["items"]["properties"]  # OA1
    ledger_fmt = [p for p in paths["/api/v1/exports/ledger"]["get"]["parameters"] if p.get("name") == "format"][0]
    assert "pdf" in ledger_fmt["schema"]["enum"]  # OA2
    cf_params = {p.get("name") for p in paths["/api/v1/banking/cashflow-forecast"]["get"]["parameters"]}
    assert {"what_if_delta_cents", "what_if_date"}.issubset(cf_params)  # OA3 + GAP-CS-08
    assert "use_submeter_kwh" in schemas["BillApproveRequest"]["properties"]  # OA4
    assert "cloud_llm_enabled" in schemas["HouseSettingsUpdate"]["properties"]  # OA5
    assert "pdf_password_vault_secret_id" in schemas["VendorProfileUpdate"]["properties"]  # OA6
    assert "landlord_notified_at" in schemas["MaintenanceTicket"]["properties"]  # OA7
    promote_props = paths["/api/v1/banking/quarantine/{event_id}/promote"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    assert "splits" in promote_props  # OA8
    skip_sec = paths["/api/v1/chores/occurrences/{occurrence_id}/skip"]["post"]["security"]
    assert all("BearerAuth" not in s for s in skip_sec)  # OA9
    pb_target = [p for p in paths["/api/v1/exports/personal-budget"]["get"]["parameters"] if p.get("name") == "target"][0]
    assert {"actual_budget", "firefly_iii"}.issubset(set(pb_target["schema"]["enum"]))  # OA10
    assert len(schemas["BillPaymentRefs"].get("allOf", [])) >= 5  # OA11
    assert len(schemas["BankTransactionEvent"].get("allOf", [])) >= 9  # OA11
    assert len(schemas["BillLineItem"].get("allOf", [])) >= 1  # GAP-05

    # Kiosk BearerAuth removed from peer swap & 202 queued on bought financial split
    swap_sec = paths["/api/v1/chores/occurrences/{occurrence_id}/swap"]["post"]["security"]
    assert all("BearerAuth" not in s for s in swap_sec)
    assert "202" in paths["/api/v1/consumables/{item_id}/bought"]["post"]["responses"]

    # Idempotency-Key header parameter across offline PWA outbox endpoints (GAP-CS-01)
    assert "IdempotencyKeyHeader" in spec["components"]["parameters"]
    for p_path in [
        "/api/v1/bills",
        "/api/v1/consumables",
        "/api/v1/consumables/{item_id}/bought",
        "/api/v1/chores/occurrences/{occurrence_id}/complete",
    ]:
        op_params = paths[p_path]["post"].get("parameters", [])
        assert any(p.get("$ref") == "#/components/parameters/IdempotencyKeyHeader" for p in op_params), (
            f"Missing IdempotencyKeyHeader on POST {p_path}"
        )

    # Rules maxLength + Split-debit + Assets + Consumables + Payments + Bills FX/Edit parity
    assert schemas["BankTransactionRuleCreate"]["properties"]["match_regex"].get("maxLength") == 256
    assert schemas["BankTransactionRuleUpdate"]["properties"]["match_regex"].get("maxLength") == 256
    assert "BankTransactionSplit" in schemas
    assert "get" in paths["/api/v1/assets/{asset_id}"]
    assert "get" in paths["/api/v1/assets/{asset_id}/service-logs"]
    assert "service_logs" in schemas["HouseholdAsset"]["properties"]
    assert "patch" in paths["/api/v1/consumables/{item_id}"]
    assert "delete" in paths["/api/v1/consumables/{item_id}"]
    consumable_create_props = paths["/api/v1/consumables"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    assert "funding_source" in consumable_create_props
    bought_props = paths["/api/v1/consumables/{item_id}/bought"]["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    assert "purchased_qty" in bought_props
    assert "get" in paths["/api/v1/payments"]
    assert {"REJECTED"}.issubset(set(schemas["PaymentRecordResponse"]["properties"]["status"]["enum"]))
    for f in ("payment_type", "resident_id", "counterparty_resident_id", "bill_ids", "osko_reference", "effective_date", "rejection_reason"):
        assert f in schemas["PaymentRecordResponse"]["properties"]
    for f in ("country_code", "gst_mode", "default_tax_rate_bps", "expected_nmi", "expected_mirn_dpi", "expected_account_ref", "template_id"):
        assert f in schemas["VendorProfileCreate"]["properties"]
        assert f in schemas["VendorProfileUpdate"]["properties"]
    for f in ("category", "default_currency", "auto_approve_tiers", "is_active"):
        assert f in schemas["VendorProfileUpdate"]["properties"]
    assert "fx_rate_micros" in schemas["BillDetail"]["properties"]
    assert {"base_currency", "is_credit_note", "tax_rate_bps"}.issubset(set(schemas["BillEditRequest"]["properties"]))
    assert {"base_currency", "vacancy_policy", "notes"}.issubset(set(schemas["ManualBillCreate"]["properties"]))
    assert {"fx_numerator", "fx_denominator", "fx_source", "fx_fee_cents"}.issubset(set(schemas["SplitPreviewRequest"]["properties"]))
    assert {"base_currency", "base_splittable_principal_cents"}.issubset(set(schemas["SplitPreviewResponse"]["properties"]))
    assert "split_rule" in schemas["LineItemAssignment"]["properties"]
    assert "is_current" in schemas["HouseRulesDocument"]["properties"]
    assert "acknowledgements" in schemas["ChoreOccurrence"]["properties"]

    # Docs hardening alignment (GAP-07, GAP-CS-05, GAP-CS-07)
    d01 = (workspace_root / "docs/01-research-and-product-vision.md").read_text(encoding="utf-8")
    assert "Cozi" in d01 and "PocketSmith" in d01
    assert "17+ Standalone Apps" in d01

    d02 = (workspace_root / "docs/02-user-personas-ux-and-governance.md").read_text(encoding="utf-8")
    assert r"\A/api/hassio_ingress/[A-Za-z0-9_-]{8,128}\Z" in d02
    assert "event.source !== window.parent" in d02
    wireframe4 = d02.split("#### Wireframe 4")[1].split("#### Wireframe 5")[0]
    assert "[ ⇄ Swap ]" not in wireframe4, "Kiosk Wireframe 4 must not render Swap button"

    d06 = (workspace_root / "docs/06-financial-ledger-and-splitting-engine.md").read_text(encoding="utf-8")
    assert "fx_denominator // 2" in d06 and "3900 Settlement & Rounding Clearing" in d06 and "personal_excluded_cents > 0" in d06

    d08 = (workspace_root / "docs/08-data-model-and-api-contracts.md").read_text(encoding="utf-8")
    assert "binary_sensor.sharehouse_cashflow_shortfall_risk" in d08


def test_tier5_schema_allof_invariants_and_subset_split(workspace_root: Path) -> None:
    # Kill M1: BillExtraction payment_refs.allOf & BillLineItem subset_split
    bill_schema = load_json(workspace_root / "specs/bill-extraction.schema.json")
    valid_bill = copy.deepcopy(bill_schema["examples"][0])
    assert not validate_json_schema_batch([valid_bill], bill_schema)[0]

    bad_bpay = copy.deepcopy(valid_bill)
    bad_bpay["payment_refs"] = {"bpay_crn": "100482910492"}
    bad_bpay_type = copy.deepcopy(valid_bill)
    bad_bpay_type["payment_refs"] = {"bpay_crn_type": "fixed"}
    bad_payid_t = copy.deepcopy(valid_bill)
    bad_payid_t["payment_refs"] = {"payid_type": "email"}
    bad_payid_v = copy.deepcopy(valid_bill)
    bad_payid_v["payment_refs"] = {"payid_value": "pay@house.au"}
    bad_bsb = copy.deepcopy(valid_bill)
    bad_bsb["payment_refs"] = {"bsb": "062-000"}
    bad_subset_empty = copy.deepcopy(valid_bill)
    bad_subset_empty["line_items"] = [{"description": "Coffee", "charge_type": "other", "amount_cents": 1500, "allocation_mode": "subset_split", "assigned_resident_ids": []}]
    bad_subset_null = copy.deepcopy(valid_bill)
    bad_subset_null["line_items"] = [{"description": "Coffee", "charge_type": "other", "amount_cents": 1500, "allocation_mode": "subset_split", "assigned_resident_ids": None}]

    bill_errs = validate_json_schema_batch(
        [bad_bpay, bad_bpay_type, bad_payid_t, bad_payid_v, bad_bsb, bad_subset_empty, bad_subset_null],
        bill_schema,
    )
    for idx, e in enumerate(bill_errs):
        assert e, f"Expected bill-extraction schema error at index {idx}"

    # Kill M2.0-M2.8: All 9 allOf invariants (I1-I8) in bank-transaction-event.schema.json
    bank_schema = load_json(workspace_root / "specs/bank-transaction-event.schema.json")
    base_up = copy.deepcopy(next(ex for ex in bank_schema["examples"] if ex["source_adapter"] == "up_api" and ex["status"] == "SETTLED"))
    base_csv = copy.deepcopy(next(ex for ex in bank_schema["examples"] if ex["source_adapter"] == "csv_import"))
    base_dkim = copy.deepcopy(next(ex for ex in bank_schema["examples"] if ex["trust_level"] == "verified_dkim_email"))

    # I1 (allOf[0]): unverified_quarantine with SHARED_HOUSE or SETTLED
    m_i1_scope = copy.deepcopy(base_up)
    m_i1_scope["trust_level"] = "unverified_quarantine"
    m_i1_scope["status"] = "PENDING_TENTATIVE"
    m_i1_scope["settled_at"] = None
    m_i1_scope["visibility_scope"] = "SHARED_HOUSE"
    m_i1_settled = copy.deepcopy(base_up)
    m_i1_settled["trust_level"] = "unverified_quarantine"
    m_i1_settled["visibility_scope"] = "PRIVATE_QUARANTINE"

    # I2a (allOf[1]): tentative_push with SETTLED or SHARED_HOUSE
    m_i2a_settled = copy.deepcopy(base_up)
    m_i2a_settled["source_adapter"] = "android_notification"
    m_i2a_settled["trust_level"] = "tentative_push"
    m_i2a_settled["visibility_scope"] = "PRIVATE_QUARANTINE"
    m_i2a_scope = copy.deepcopy(m_i2a_settled)
    m_i2a_scope["status"] = "PENDING_TENTATIVE"
    m_i2a_scope["settled_at"] = None
    m_i2a_scope["visibility_scope"] = "SHARED_HOUSE"

    # I2b (allOf[2]): verified_dkim_email with SETTLED
    m_i2b_settled = copy.deepcopy(base_dkim)
    m_i2b_settled["status"] = "SETTLED"
    m_i2b_settled["settled_at"] = "2026-04-02T04:00:00Z"

    # I3 (allOf[3]): HELD / PENDING_TENTATIVE with non-null settled_at
    m_i3_held = copy.deepcopy(next(ex for ex in bank_schema["examples"] if ex["status"] == "HELD"))
    m_i3_held["settled_at"] = "2026-04-12T05:00:00Z"

    # I4 (allOf[4]): API adapter with authoritative_file
    m_i4 = copy.deepcopy(base_up)
    m_i4["trust_level"] = "authoritative_file"

    # I5 (allOf[5]): file adapter with authoritative_api
    m_i5 = copy.deepcopy(base_csv)
    m_i5["trust_level"] = "authoritative_api"

    # I6 (allOf[6]): email_alert with tentative_push
    m_i6 = copy.deepcopy(base_dkim)
    m_i6["trust_level"] = "tentative_push"
    m_i6["visibility_scope"] = "PRIVATE_QUARANTINE"

    # I7 (allOf[7]): android_notification with verified_dkim_email
    m_i7 = copy.deepcopy(m_i2a_scope)
    m_i7["trust_level"] = "verified_dkim_email"
    m_i7["visibility_scope"] = "PRIVATE_QUARANTINE"

    # I8 (allOf[8]): verified_dkim_email with failed SPF/DKIM/DMARC
    m_i8_spf = copy.deepcopy(base_dkim)
    m_i8_spf["email_auth"]["spf"] = "fail"

    bank_errs = validate_json_schema_batch(
        [m_i1_scope, m_i1_settled, m_i2a_settled, m_i2a_scope, m_i2b_settled, m_i3_held, m_i4, m_i5, m_i6, m_i7, m_i8_spf],
        bank_schema,
    )
    for idx, e in enumerate(bank_errs):
        assert e, f"Expected bank-transaction-event schema allOf error at index {idx}"


def test_tier5_f27_traceability_and_cross_doc_count_consistency(
    workspace_root: Path, sqlite_file_db: sqlite3.Connection
) -> None:
    # Kill M5: F27 traceability across authoritative project & verification docs
    project_md = (workspace_root / "PROJECT.md").read_text(encoding="utf-8")
    test_infra = (workspace_root / "TEST_INFRA.md").read_text(encoding="utf-8")
    test_ready = (workspace_root / "TEST_READY.md").read_text(encoding="utf-8")
    readme = (workspace_root / "README.md").read_text(encoding="utf-8")
    d08 = (workspace_root / "docs/08-data-model-and-api-contracts.md").read_text(encoding="utf-8")
    d09 = (workspace_root / "docs/09-implementation-roadmap-and-testing-plan.md").read_text(encoding="utf-8")

    for doc_name, txt in [
        ("PROJECT.md", project_md),
        ("TEST_INFRA.md", test_infra),
        ("TEST_READY.md", test_ready),
        ("docs/09", d09),
    ]:
        assert "F27" in txt, f"F27 traceability missing in {doc_name}"

    # Verify live DDL & OpenAPI counts match docs/08 and docs/09
    tbl_count = sqlite_file_db.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchone()[0]
    trg_count = sqlite_file_db.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'"
    ).fetchone()[0]
    coa_count = sqlite_file_db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    spec = load_yaml(workspace_root / "specs/openapi.yaml")
    path_count = len(spec["paths"])
    schema_count = len(spec["components"]["schemas"])

    assert f"**{tbl_count} relational tables**" in d08
    assert f"**{trg_count} enforcement triggers**" in d08
    assert f"{trg_count} SQLite triggers" in d08
    assert f"**{path_count} paths**" in d08
    assert f"**{schema_count} component schemas**" in d08
    assert f"{tbl_count} tables, {coa_count} CoA rows, and {trg_count} triggers" in d09

    # Verify 5-tier & total collected count consistency across root docs
    tier5_count = len([n for n in globals() if n.startswith("test_")])
    total_tests = 125 + tier5_count
    assert f"`{total_tests}`" in test_ready
    assert f"**{total_tests}**" in test_ready
    assert "tier5" in test_ready
    assert f"{total_tests}" in test_infra
    assert f"`{tier5_count}`" in test_infra
    assert "5-tier" in readme and "Tiers 1–5" in readme
    assert f"{total_tests}" in d09 and f"`{tier5_count}`" in d09
    assert f"{total_tests}/{total_tests}" in project_md
