"""Tier 4: Realistic Australian share-house E2E scenarios & full F01-F26 feature traceability.

Exercises specs/schema.sql (file-backed SQLite WAL), specs/bill-extraction.schema.json,
specs/bank-transaction-event.schema.json, exact integer/Fraction financial engines,
and substantive traceability across all 26 product features F01-F26.
"""

from __future__ import annotations

import datetime
import hashlib
import re
import sqlite3
import uuid
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.tier4


# ---------------------------------------------------------------------------
# Scenario 1: Origin Energy Arrears + Up Bank HELD->SETTLED + 3-Month Hamilton
# ---------------------------------------------------------------------------


def test_scenario1_origin_energy_arrears_up_bpay_and_3month_hamilton(
    bill_extraction_schema: dict[str, Any],
    bank_tx_event_schema: dict[str, Any],
    sqlite_file_db: sqlite3.Connection,
    e2e: Any,
) -> None:
    # Step 1: Origin Energy Q1 bill with carried-over arrears
    bill = e2e.make_valid_bill_payload(
        bill_extraction_schema,
        vendor_name="Origin Energy",
        category="electricity",
        currency="AUD",
        issue_date="2026-04-01",
        due_date="2026-04-22",
        period_start="2026-01-01",
        period_end="2026-03-31",
        previous_balance_cents=15000,
        payments_received_cents=5000,
        new_charges_cents=10000,
        adjustments_credits_cents=0,
        tax_cents=909,
        total_amount_due_cents=20000,
        meter_read_type="actual",
        payment_method="manual",
        extraction_tier="template",
        confidence_score=0.98,
        validation_status="PASS",
        payment_refs={
            "bpay_biller_code": "10652",
            "bpay_crn": "400012345678",
            "bpay_crn_type": "fixed",
        },
        utility_identifiers={
            "nmi": "63051234567",
            "account_ref": "A-99887766",
            "invoice_number": "OE-2026-Q1",
        },
        usage={"quantity": 312.5, "unit": "kWh"},
    )
    assert e2e.validate_json_schema(bill, bill_extraction_schema) == []

    # Accounting identity & anti-double-counting principal
    assert (
        bill["previous_balance_cents"]
        - bill["payments_received_cents"]
        + bill["new_charges_cents"]
        + bill["adjustments_credits_cents"]
        == bill["total_amount_due_cents"]
    )
    splittable_principal = bill["new_charges_cents"] + bill["adjustments_credits_cents"]
    assert splittable_principal == 10000  # Carried-over $100 arrears NOT double-counted

    # Step 2: 3 consecutive months of 3-way Hamilton split + rotating cent-debt
    weights = {"alex": 1, "brianna": 1, "chloe": 1}
    debt = {r: Fraction(0) for r in weights}
    monthly_splits: list[dict[str, int]] = []
    extra_cent_payers: list[str] = []
    for _ in range(3):
        alloc, debt = e2e.hamilton_split_with_cent_debt(splittable_principal, weights, debt)
        assert sum(alloc.values()) == 10000
        assert max(alloc.values()) - min(alloc.values()) == 1
        monthly_splits.append(alloc)
        extra_cent_payers.append(next(r for r, v in alloc.items() if v == 3334))

    assert len(set(extra_cent_payers)) == 3, f"Extra cent must rotate across all 3 residents: {extra_cent_payers}"
    for r in weights:
        assert sum(m[r] for m in monthly_splits) == 10000
        assert debt[r] == 0

    # Step 3: Up Bank webhook HELD -> SETTLED idempotency
    tx_hash = e2e.compute_bank_dedup_hash(
        "acct-up-house", "2026-04-21", "debit", 10000, "BPAY Origin Energy 10652", 90000
    )
    event_held = e2e.make_valid_bank_event_payload(
        bank_tx_event_schema,
        event_id=str(uuid.uuid4()),
        external_tx_id="up-tx-origin-001",
        dedup_hash=tx_hash,
        source_adapter="up_api",
        trust_level="authoritative_api",
        status="HELD",
        account_id="acct-up-house",
        direction="debit",
        amount_cents=10000,
        occurred_at="2026-04-21T01:00:00Z",
        settled_at=None,
        payment_rail="bpay",
        bpay_biller_code="10652",
        bpay_crn="400012345678",
        osko_reference=None,
        counterparty_name="Origin Energy",
        description="BPAY Origin Energy 10652",
        visibility_scope="SHARED_HOUSE",
    )
    event_settled = dict(
        event_held,
        event_id=str(uuid.uuid4()),
        status="SETTLED",
        settled_at="2026-04-21T02:15:00Z",
    )
    errs_held, errs_settled = e2e.validate_json_schema_batch(
        [event_held, event_settled], bank_tx_event_schema
    )
    assert errs_held == [] and errs_settled == []

    # Step 4: Persist in file-backed SQLite WAL DB and verify balanced double-entry ledger
    assert str(sqlite_file_db.execute("PRAGMA journal_mode;").fetchone()[0]).lower() == "wal"

    res_tbl = e2e.find_table(sqlite_file_db, ["residents", "users", "housemates", "members"], [r"resident"])
    bills_tbl = e2e.find_table(sqlite_file_db, ["bills", "extracted_bills", "invoices"], [r"\bbills?\b"])
    bt_tbl = e2e.find_table(sqlite_file_db, ["bank_transactions", "bank_transaction_events"], [r"bank_transaction"])
    rec_tbl = e2e.find_table(
        sqlite_file_db,
        ["reconciliation_links", "reconciliations", "payment_reconciliations", "bill_reconciliations"],
        [r"reconcil"],
    )
    assert res_tbl and bills_tbl and bt_tbl and rec_tbl

    role_col = e2e.find_column(sqlite_file_db, res_tbl, ["role", "rbac_role"], [r"role"])
    assert role_col is not None, f"role column missing on {res_tbl}"
    res_ids = {
        name: e2e.insert_minimal_row(
            sqlite_file_db,
            res_tbl,
            overrides={role_col: "admin" if name == "alex" else "member"},
        )
        for name in ("alex", "brianna", "chloe")
    }

    bill_overrides: dict[str, Any] = {}
    for k in (
        "vendor_name",
        "category",
        "currency",
        "issue_date",
        "due_date",
        "period_start",
        "period_end",
        "new_charges_cents",
        "previous_balance_cents",
        "payments_received_cents",
        "adjustments_credits_cents",
        "tax_cents",
        "total_amount_due_cents",
        "meter_read_type",
        "payment_method",
        "extraction_tier",
        "confidence_score",
        "validation_status",
    ):
        col = e2e.find_column(sqlite_file_db, bills_tbl, [k])
        if col:
            bill_overrides[col] = bill[k]
    bill_id = e2e.insert_minimal_row(sqlite_file_db, bills_tbl, overrides=bill_overrides)

    # Idempotent bank transaction insert (HELD -> updated to SETTLED via external_tx_id)
    bt_overrides: dict[str, Any] = {}
    for k in (
        "external_tx_id",
        "dedup_hash",
        "source_adapter",
        "trust_level",
        "status",
        "direction",
        "amount_cents",
        "currency",
        "occurred_at",
        "settled_at",
        "description",
        "payment_rail",
        "visibility_scope",
    ):
        col = e2e.find_column(sqlite_file_db, bt_tbl, [k])
        if col:
            bt_overrides[col] = event_settled[k]
    bt_id = e2e.insert_minimal_row(sqlite_file_db, bt_tbl, overrides=bt_overrides)

    # Reconciliation link connecting bank transaction & bill
    rec_overrides: dict[str, Any] = {}
    for fk in e2e.table_foreign_keys(sqlite_file_db, rec_tbl):
        if fk["table"].lower() == bills_tbl.lower():
            rec_overrides[fk["from"]] = bill_id
        elif fk["table"].lower() == bt_tbl.lower():
            rec_overrides[fk["from"]] = bt_id
    e2e.insert_minimal_row(sqlite_file_db, rec_tbl, overrides=rec_overrides)

    ledger_info = e2e.resolve_ledger_schema(sqlite_file_db)
    m1 = monthly_splits[0]
    e2e.post_journal_entry(
        sqlite_file_db,
        ledger_info,
        "Origin Energy Q1 accrual (arrears excluded)",
        [
            ("expense:electricity", 10000, 0, None),
            ("receivable:alex", 0, m1["alex"], res_ids["alex"]),
            ("receivable:brianna", 0, m1["brianna"], res_ids["brianna"]),
            ("receivable:chloe", 0, m1["chloe"], res_ids["chloe"]),
        ],
    )
    e2e.post_journal_entry(
        sqlite_file_db,
        ledger_info,
        "Origin Energy BPAY settlement via Up Bank",
        [
            ("payable:origin_energy", 10000, 0, None),
            ("asset:house_bank", 0, 10000, None),
        ],
    )
    e2e.assert_all_journal_entries_balanced(sqlite_file_db, ledger_info)


# ---------------------------------------------------------------------------
# Scenario 2: Sydney Water GST-Free + 90-Day Occupancy Proration + Move-Out
# ---------------------------------------------------------------------------


def test_scenario2_sydney_water_gst_free_proration_vacancy_and_moveout(
    bill_extraction_schema: dict[str, Any],
    sqlite_file_db: sqlite3.Connection,
    e2e: Any,
) -> None:
    # Step 1: GST-free Sydney Water bill
    water_bill = e2e.make_valid_bill_payload(
        bill_extraction_schema,
        vendor_name="Sydney Water",
        category="water",
        currency="AUD",
        issue_date="2026-07-01",
        due_date="2026-07-22",
        period_start="2026-04-01",
        period_end="2026-06-29",
        previous_balance_cents=0,
        payments_received_cents=0,
        new_charges_cents=27000,
        adjustments_credits_cents=0,
        tax_cents=0,
        total_amount_due_cents=27000,
        payment_method="direct_debit",
        usage={"quantity": 42.0, "unit": "kL"},
    )
    assert e2e.validate_json_schema(water_bill, bill_extraction_schema) == []

    # Step 2: 90-day occupancy proration across all 3 vacancy policies
    p_start = datetime.date(2026, 4, 1)
    p_end = datetime.date(2026, 6, 29)  # 90 days inclusive
    assert (p_end - p_start).days + 1 == 90
    occupancies = [
        ("alex", datetime.date(2026, 4, 1), datetime.date(2026, 6, 29)),     # 90d
        ("brianna", datetime.date(2026, 4, 1), datetime.date(2026, 4, 30)),  # 30d
        ("devon", datetime.date(2026, 5, 31), datetime.date(2026, 6, 29)),   # 30d (30d gap 05-01..05-30)
        ("chloe", datetime.date(2026, 4, 1), datetime.date(2026, 6, 29)),    # 90d
    ]

    res_absorb = e2e.prorate_by_occupancy_days(27000, p_start, p_end, 3, occupancies, "absorb_by_active")
    res_fund = e2e.prorate_by_occupancy_days(27000, p_start, p_end, 3, occupancies, "charge_house_fund")
    res_landlord = e2e.prorate_by_occupancy_days(27000, p_start, p_end, 3, occupancies, "charge_landlord")

    assert res_absorb == {"alex": 10500, "chloe": 10500, "brianna": 3000, "devon": 3000}
    assert res_fund == {"alex": 9000, "chloe": 9000, "brianna": 3000, "devon": 3000, "__house_fund__": 3000}
    assert res_landlord == {"alex": 9000, "chloe": 9000, "brianna": 3000, "devon": 3000, "__landlord__": 3000}

    # Prime-cent conservation across all 3 policies
    for policy in sorted(e2e.VACANCY_POLICIES):
        prime_shares = e2e.prorate_by_occupancy_days(27001, p_start, p_end, 3, occupancies, policy)
        assert sum(prime_shares.values()) == 27001

    # Step 3: Move-out final settlement & former_tenant transition in SQLite
    res_tbl = e2e.find_table(sqlite_file_db, ["residents", "users", "housemates", "members"], [r"resident"])
    occ_tbl = e2e.find_table(sqlite_file_db, ["occupancies", "resident_occupancies", "tenancies", "room_occupancies"], [r"occupanc|tenanc"])
    assert res_tbl and occ_tbl
    role_col = e2e.find_column(sqlite_file_db, res_tbl, ["role", "rbac_role"], [r"role"])
    assert role_col is not None, f"role column missing on {res_tbl}"
    pk_col = next((c["name"] for c in e2e.table_columns(sqlite_file_db, res_tbl) if c["pk"] == 1), "id")

    brianna_id = e2e.insert_minimal_row(
        sqlite_file_db, res_tbl, overrides={role_col: "member"}
    )
    occ_overrides: dict[str, Any] = {}
    for fk in e2e.table_foreign_keys(sqlite_file_db, occ_tbl):
        if fk["table"].lower() == res_tbl.lower():
            target_col = fk["to"]
            if target_col and target_col.lower() != pk_col.lower():
                fk_val = sqlite_file_db.execute(
                    f'SELECT "{target_col}" FROM "{res_tbl}" WHERE "{pk_col}" = ?',
                    (brianna_id,),
                ).fetchone()[0]
            else:
                fk_val = brianna_id
            occ_overrides[fk["from"]] = fk_val
    e2e.insert_minimal_row(sqlite_file_db, occ_tbl, overrides=occ_overrides)

    ledger_info = e2e.resolve_ledger_schema(sqlite_file_db)
    # Accrue Brianna's final charges (3000 water + 25000 rent = 28000)
    e2e.post_journal_entry(
        sqlite_file_db,
        ledger_info,
        "Brianna April rent + prorated Sydney Water",
        [
            ("receivable:brianna", 28000, 0, brianna_id),
            ("income:rent_pool", 0, 25000, None),
            ("income:water_pool", 0, 3000, None),
        ],
    )
    # Brianna pays $250 rent
    e2e.post_journal_entry(
        sqlite_file_db,
        ledger_info,
        "Brianna rent payment",
        [
            ("asset:house_bank", 25000, 0, None),
            ("receivable:brianna", 0, 25000, brianna_id),
        ],
    )
    # Final move-out bond settlement: $30 deducted from $1,000 bond -> $970 refunded
    e2e.post_journal_entry(
        sqlite_file_db,
        ledger_info,
        "Brianna move-out bond settlement",
        [
            ("liability:bond_brianna", 100000, 0, brianna_id),
            ("receivable:brianna", 0, 3000, brianna_id),
            ("asset:house_bank", 0, 97000, None),
        ],
    )

    # Transition Brianna to former_tenant
    sqlite_file_db.execute(
        f'UPDATE "{res_tbl}" SET "{role_col}" = ? WHERE "{pk_col}" = ?',
        ("former_tenant", brianna_id),
    )
    stored_role = sqlite_file_db.execute(
        f'SELECT "{role_col}" FROM "{res_tbl}" WHERE "{pk_col}" = ?',
        (brianna_id,),
    ).fetchone()[0]
    assert stored_role == "former_tenant"

    # Brianna's net receivable balance == 0
    brianna_acct = ledger_info["acct_cache"].get("receivable:brianna", "receivable:brianna")
    row = sqlite_file_db.execute(
        f'SELECT SUM("{ledger_info["debit_col"]}") - SUM("{ledger_info["credit_col"]}") '
        f'FROM "{ledger_info["ll_tbl"]}" WHERE "{ledger_info["acct_col"]}" = ?',
        (brianna_acct,),
    ).fetchone()
    assert row[0] == 0
    e2e.assert_all_journal_entries_balanced(sqlite_file_db, ledger_info)


# ---------------------------------------------------------------------------
# Scenario 3: Solar Credit Note & Amended Bill Reversing Entries (Immutability)
# ---------------------------------------------------------------------------


def test_scenario3_solar_credit_note_and_amended_bill_reversing_entries(
    bill_extraction_schema: dict[str, Any],
    sqlite_file_db: sqlite3.Connection,
    e2e: Any,
) -> None:
    # Step 1: Solar feed-in credit note validation (negative total allowed)
    solar_credit = e2e.make_valid_bill_payload(
        bill_extraction_schema,
        vendor_name="Amber Electric",
        category="electricity",
        new_charges_cents=0,
        previous_balance_cents=0,
        payments_received_cents=0,
        adjustments_credits_cents=-4500,
        tax_cents=0,
        total_amount_due_cents=-4500,
        validation_status="PASS",
    )
    assert e2e.validate_json_schema(solar_credit, bill_extraction_schema) == []

    # Step 2: SQLite posted immutability + reversal + replacement + credit
    ledger_info = e2e.resolve_ledger_schema(sqlite_file_db)

    # Entry #1: Original estimated bill $180.00
    je1_id, ll1_ids = e2e.post_journal_entry(
        sqlite_file_db,
        ledger_info,
        "Entry 1: Estimated electricity bill",
        [
            ("expense:utility", 18000, 0, None),
            ("receivable:r1", 0, 6000, None),
            ("receivable:r2", 0, 6000, None),
            ("receivable:r3", 0, 6000, None),
        ],
    )

    # Posted Entry #1 and its ledger_lines MUST reject self-assignment UPDATE and DELETE!
    je_mut_col = ledger_info["je_desc_col"] or next(
        (c["name"] for c in e2e.table_columns(sqlite_file_db, ledger_info["je_tbl"]) if c["pk"] == 0),
        ledger_info["je_pk"],
    )
    with pytest.raises(sqlite3.Error) as exc_je_upd:
        sqlite_file_db.execute(
            f'UPDATE "{ledger_info["je_tbl"]}" SET "{je_mut_col}" = "{je_mut_col}" WHERE "{ledger_info["je_pk"]}" = ?',
            (je1_id,),
        )
    assert "foreign key" not in str(exc_je_upd.value).lower(), (
        f"Posted journal_entries UPDATE failed due to FK instead of trigger: {exc_je_upd.value}"
    )
    with pytest.raises(sqlite3.Error) as exc_je_del:
        sqlite_file_db.execute(
            f'DELETE FROM "{ledger_info["je_tbl"]}" WHERE "{ledger_info["je_pk"]}" = ?',
            (je1_id,),
        )
    assert "foreign key" not in str(exc_je_del.value).lower(), (
        f"Posted {ledger_info['je_tbl']} DELETE failed due to FK instead of BEFORE DELETE trigger: {exc_je_del.value}"
    )
    with pytest.raises(sqlite3.Error) as exc_ll_upd:
        sqlite_file_db.execute(
            f'UPDATE "{ledger_info["ll_tbl"]}" SET "{ledger_info["debit_col"]}" = "{ledger_info["debit_col"]}" '
            f'WHERE "{ledger_info["ll_pk"]}" = ?',
            (ll1_ids[0],),
        )
    assert "foreign key" not in str(exc_ll_upd.value).lower(), (
        f"Posted ledger_lines UPDATE failed due to FK instead of trigger: {exc_ll_upd.value}"
    )
    with pytest.raises(sqlite3.Error):
        sqlite_file_db.execute(
            f'DELETE FROM "{ledger_info["ll_tbl"]}" WHERE "{ledger_info["ll_pk"]}" = ?',
            (ll1_ids[0],),
        )

    # Entry #2: Reversing entry for $180.00
    e2e.post_journal_entry(
        sqlite_file_db,
        ledger_info,
        "Entry 2: Reversal of estimated electricity bill",
        [
            ("receivable:r1", 6000, 0, None),
            ("receivable:r2", 6000, 0, None),
            ("receivable:r3", 6000, 0, None),
            ("expense:utility", 0, 18000, None),
        ],
    )
    # Entry #3: Amended actual-read bill $156.00
    e2e.post_journal_entry(
        sqlite_file_db,
        ledger_info,
        "Entry 3: Amended actual-read electricity bill",
        [
            ("expense:utility", 15600, 0, None),
            ("receivable:r1", 0, 5200, None),
            ("receivable:r2", 0, 5200, None),
            ("receivable:r3", 0, 5200, None),
        ],
    )
    # Entry #4: Solar feed-in credit -$45.00
    e2e.post_journal_entry(
        sqlite_file_db,
        ledger_info,
        "Entry 4: Solar feed-in credit note",
        [
            ("receivable:r1", 1500, 0, None),
            ("receivable:r2", 1500, 0, None),
            ("receivable:r3", 1500, 0, None),
            ("expense:utility", 0, 4500, None),
        ],
    )

    je_count = sqlite_file_db.execute(f'SELECT COUNT(*) FROM "{ledger_info["je_tbl"]}"').fetchone()[0]
    assert je_count == 4, f"Expected all 4 audit-trail journal entries preserved, got {je_count}"
    e2e.assert_all_journal_entries_balanced(sqlite_file_db, ledger_info)

    expense_acct = ledger_info["acct_cache"].get("expense:utility", "expense:utility")
    net_util = sqlite_file_db.execute(
        f'SELECT SUM("{ledger_info["debit_col"]}") - SUM("{ledger_info["credit_col"]}") '
        f'FROM "{ledger_info["ll_tbl"]}" WHERE "{ledger_info["acct_col"]}" = ?',
        (expense_acct,),
    ).fetchone()[0]
    assert net_util == 11100  # 18000 - 18000 + 15600 - 4500 = 11100 (3700 per housemate)


# ---------------------------------------------------------------------------
# Scenario 4: CommBank CSV Same-Day Running-Balance Dedup & Osko Overpayment
# ---------------------------------------------------------------------------


def test_scenario4_commbank_csv_same_day_dedup_and_osko_overpayment(
    bank_tx_event_schema: dict[str, Any],
    sqlite_file_db: sqlite3.Connection,
    e2e: Any,
) -> None:
    # Step 1: Two identical $250.00 rent deposits on same day distinguished by running_balance_cents
    h1 = e2e.compute_bank_dedup_hash(
        "cba-house-01", "2026-05-01", "credit", 25000, "Fast Transfer From Rent", 125000
    )
    h2 = e2e.compute_bank_dedup_hash(
        "cba-house-01", "2026-05-01", "credit", 25000, "Fast Transfer From Rent", 150000
    )
    assert h1 != h2 and len(h1) == 64 and len(h2) == 64

    ev1 = e2e.make_valid_bank_event_payload(
        bank_tx_event_schema,
        event_id=str(uuid.uuid4()),
        external_tx_id=None,
        dedup_hash=h1,
        source_adapter="csv_import",
        trust_level="authoritative_file",
        status="SETTLED",
        account_id="cba-house-01",
        direction="credit",
        amount_cents=25000,
        occurred_at="2026-05-01T00:00:00Z",
        settled_at="2026-05-01T00:00:00Z",
        running_balance_cents=125000,
        description="Fast Transfer From Rent",
        visibility_scope="SHARED_HOUSE",
    )
    ev2 = dict(ev1, event_id=str(uuid.uuid4()), dedup_hash=h2, running_balance_cents=150000)

    # Step 2: Lump-sum Osko transfer $350.00 covering 3 open items ($313.34) + $36.66 overpayment credit
    ev_osko = e2e.make_valid_bank_event_payload(
        bank_tx_event_schema,
        event_id=str(uuid.uuid4()),
        dedup_hash=hashlib.sha256(b"chloe-osko-lump-sum-35000").hexdigest(),
        amount_cents=35000,
        payment_rail="npp_osko",
        osko_reference="Chloe rent elec water plus extra for next week",
        description="NPP Osko Fast Transfer - Chloe rent elec water plus extra for next week",
        visibility_scope="SHARED_HOUSE",
    )
    assert all(
        errs == []
        for errs in e2e.validate_json_schema_batch([ev1, ev2, ev_osko], bank_tx_event_schema)
    )

    bt_tbl = e2e.find_table(sqlite_file_db, ["bank_transactions", "bank_transaction_events"], [r"bank_transaction"])
    assert bt_tbl is not None
    dedup_col = e2e.find_column(sqlite_file_db, bt_tbl, ["dedup_hash"], [r"dedup.*hash"])
    amt_col = e2e.find_column(sqlite_file_db, bt_tbl, ["amount_cents"], [r"amount_cents"])
    vis_col = e2e.find_column(sqlite_file_db, bt_tbl, ["visibility_scope"], [r"visibility"])
    assert dedup_col and amt_col and vis_col

    e2e.insert_minimal_row(
        sqlite_file_db, bt_tbl, overrides={dedup_col: h1, amt_col: 25000, vis_col: "SHARED_HOUSE"}
    )
    e2e.insert_minimal_row(
        sqlite_file_db, bt_tbl, overrides={dedup_col: h2, amt_col: 25000, vis_col: "SHARED_HOUSE"}
    )
    assert sqlite_file_db.execute(f'SELECT COUNT(*) FROM "{bt_tbl}"').fetchone()[0] == 2

    # Idempotent CSV re-import of Row 1 MUST be rejected via UNIQUE(dedup_hash)
    with pytest.raises(sqlite3.IntegrityError):
        e2e.insert_minimal_row(
            sqlite_file_db, bt_tbl, overrides={dedup_col: h1, amt_col: 25000, vis_col: "SHARED_HOUSE"}
        )

    # Lump-sum matching & overpayment credit liability posting
    open_items = 25000 + 3334 + 3000
    assert open_items == 31334
    overpayment_credit = 35000 - open_items
    assert overpayment_credit == 3666

    ledger_info = e2e.resolve_ledger_schema(sqlite_file_db)
    e2e.post_journal_entry(
        sqlite_file_db,
        ledger_info,
        "Chloe lump-sum Osko payment with overpayment credit",
        [
            ("asset:house_bank", 35000, 0, None),
            ("receivable:chloe_rent", 0, 25000, None),
            ("receivable:chloe_elec", 0, 3334, None),
            ("receivable:chloe_water", 0, 3000, None),
            ("liability:chloe_prepayment_credit", 0, overpayment_credit, None),
        ],
    )
    e2e.assert_all_journal_entries_balanced(sqlite_file_db, ledger_info)


# ---------------------------------------------------------------------------
# Scenario 5: Spoofed Email Quarantine, CDR Upgrade, Private Coffee & Audit Log
# ---------------------------------------------------------------------------


def test_scenario5_spoofed_email_quarantine_cdr_upgrade_and_private_coffee(
    bank_tx_event_schema: dict[str, Any],
    sqlite_file_db: sqlite3.Connection,
    e2e: Any,
) -> None:
    # Step 1: Spoofed PayID email (unverified_quarantine)
    spoofed = e2e.make_valid_bank_event_payload(
        bank_tx_event_schema,
        event_id=str(uuid.uuid4()),
        external_tx_id=None,
        dedup_hash=hashlib.sha256(b"spoofed-payid-email").hexdigest(),
        source_adapter="email_alert",
        trust_level="unverified_quarantine",
        status="PENDING_TENTATIVE",
        account_id="acct-westpac-01",
        direction="credit",
        amount_cents=50000,
        occurred_at="2026-05-10T08:00:00Z",
        settled_at=None,
        payment_rail="payid",
        osko_reference="FAKE-RENT-500",
        visibility_scope="PRIVATE_QUARANTINE",
    )

    # Step 2: DKIM-verified Westpac alert upgraded by BankSync CDR within +-3d
    dkim_alert = e2e.make_valid_bank_event_payload(
        bank_tx_event_schema,
        event_id=str(uuid.uuid4()),
        external_tx_id=None,
        dedup_hash=hashlib.sha256(b"westpac-dkim-wk19").hexdigest(),
        source_adapter="email_alert",
        trust_level="verified_dkim_email",
        status="PENDING_TENTATIVE",
        account_id="acct-westpac-01",
        direction="credit",
        amount_cents=25000,
        occurred_at="2026-05-10T08:15:00Z",
        settled_at=None,
        osko_reference="ALEX-RENT-WK19",
        description="Westpac Credit Alert ALEX-RENT-WK19",
        visibility_scope="SHARED_HOUSE",
    )
    cdr_settled = e2e.make_valid_bank_event_payload(
        bank_tx_event_schema,
        event_id=str(uuid.uuid4()),
        external_tx_id="cdr-wp-884422",
        dedup_hash=hashlib.sha256(b"banksync-cdr-wk19").hexdigest(),
        source_adapter="banksync",
        trust_level="authoritative_api",
        status="SETTLED",
        account_id="acct-westpac-01",
        direction="credit",
        amount_cents=25000,
        occurred_at="2026-05-12T03:00:00Z",  # 42.75h later (<= 72h)
        settled_at="2026-05-12T03:00:00Z",
        osko_reference="ALEX-RENT-WK19",
        description="OSKO PAYMENT ALEX-RENT-WK19",
        visibility_scope="SHARED_HOUSE",
    )
    next_week_rent = dict(
        cdr_settled,
        event_id=str(uuid.uuid4()),
        external_tx_id="cdr-wp-889999",
        dedup_hash=hashlib.sha256(b"banksync-cdr-wk20").hexdigest(),
        occurred_at="2026-05-17T08:15:00Z",  # 7 days later (> 3d)
        settled_at="2026-05-17T08:15:00Z",
    )

    # Step 3: Personal coffee debit on mixed account (PRIVATE_QUARANTINE)
    personal_coffee = e2e.make_valid_bank_event_payload(
        bank_tx_event_schema,
        event_id=str(uuid.uuid4()),
        dedup_hash=hashlib.sha256(b"proud-mary-coffee-550").hexdigest(),
        source_adapter="up_api",
        direction="debit",
        amount_cents=550,
        counterparty_name="Proud Mary Coffee",
        description="Card Purchase Proud Mary Coffee Collingwood",
        payment_rail="card",
        osko_reference=None,
        visibility_scope="PRIVATE_QUARANTINE",
    )

    all_events = [spoofed, dkim_alert, cdr_settled, next_week_rent, personal_coffee]
    for idx, errs in enumerate(e2e.validate_json_schema_batch(all_events, bank_tx_event_schema), start=1):
        assert errs == [], f"Scenario 5 event #{idx} failed schema validation: {errs}"

    # Upgrade logic assertions
    assert e2e.can_upgrade_tentative_event(spoofed, cdr_settled) is False
    assert e2e.can_upgrade_tentative_event(dkim_alert, cdr_settled) is True
    assert e2e.can_upgrade_tentative_event(dkim_alert, next_week_rent) is False

    # SQLite fail-closed PRIVATE_QUARANTINE verification
    bt_tbl = e2e.find_table(sqlite_file_db, ["bank_transactions", "bank_transaction_events"], [r"bank_transaction"])
    assert bt_tbl is not None
    cols_by_name = {c["name"]: c for c in e2e.table_columns(sqlite_file_db, bt_tbl)}
    vis_col = e2e.find_column(sqlite_file_db, bt_tbl, ["visibility_scope"], [r"visibility"])
    amt_col = e2e.find_column(sqlite_file_db, bt_tbl, ["amount_cents"], [r"amount_cents"])
    desc_col = e2e.find_column(sqlite_file_db, bt_tbl, ["description", "counterparty_name"], [r"desc|counterparty"])
    assert vis_col and amt_col and desc_col

    # Insert coffee omitting visibility_scope if column has default -> MUST default to PRIVATE_QUARANTINE!
    if cols_by_name[vis_col]["dflt_value"] is not None:
        e2e.insert_minimal_row(
            sqlite_file_db,
            bt_tbl,
            overrides={amt_col: 550, desc_col: "Proud Mary Coffee"},
            omit_columns=[vis_col],
        )
    else:
        with pytest.raises(sqlite3.IntegrityError):
            e2e.insert_minimal_row(
                sqlite_file_db,
                bt_tbl,
                overrides={amt_col: 550, desc_col: "Proud Mary Coffee"},
                omit_columns=[vis_col],
            )
        e2e.insert_minimal_row(
            sqlite_file_db,
            bt_tbl,
            overrides={amt_col: 550, desc_col: "Proud Mary Coffee", vis_col: "PRIVATE_QUARANTINE"},
        )

    # Insert Alex's shared house rent credit
    e2e.insert_minimal_row(
        sqlite_file_db,
        bt_tbl,
        overrides={amt_col: 25000, desc_col: "OSKO PAYMENT ALEX-RENT-WK19", vis_col: "SHARED_HOUSE"},
    )

    shared_rows = sqlite_file_db.execute(
        f'SELECT "{desc_col}", "{amt_col}" FROM "{bt_tbl}" WHERE "{vis_col}" = ?',
        ("SHARED_HOUSE",),
    ).fetchall()
    assert len(shared_rows) == 1, (
        f"Expected strictly 1 SHARED_HOUSE row (private coffee MUST NOT leak!), got: {shared_rows}"
    )
    assert "Proud Mary Coffee" not in str(shared_rows)
    assert shared_rows[0][1] == 25000

    # Step 4: Append-only audit log trigger enforcement (UPDATE & DELETE rejected)
    audit_tbl = e2e.find_table(sqlite_file_db, ["audit_events", "audit_log", "audit_logs"], [r"audit"])
    assert audit_tbl is not None
    audit_pk = e2e.insert_minimal_row(sqlite_file_db, audit_tbl)
    audit_cols = e2e.table_columns(sqlite_file_db, audit_tbl)
    audit_pk_col = next((c["name"] for c in audit_cols if c["pk"] == 1), "rowid")
    audit_mut_col = next((c["name"] for c in audit_cols if c["pk"] == 0), audit_pk_col)

    with pytest.raises(sqlite3.Error) as exc_upd:
        sqlite_file_db.execute(
            f'UPDATE "{audit_tbl}" SET "{audit_mut_col}" = "{audit_mut_col}" WHERE "{audit_pk_col}" = ?',
            (audit_pk,),
        )
    assert "foreign key" not in str(exc_upd.value).lower(), (
        f"Audit UPDATE failed due to FK constraint instead of BEFORE UPDATE trigger: {exc_upd.value}"
    )
    with pytest.raises(sqlite3.Error):
        sqlite_file_db.execute(
            f'DELETE FROM "{audit_tbl}" WHERE "{audit_pk_col}" = ?',
            (audit_pk,),
        )


# ---------------------------------------------------------------------------
# Scenario 6: Full Feature Inventory Traceability Check (F01 - F26)
# ---------------------------------------------------------------------------

# Each entry: (assigned_files, list_of_(min_matches, tuple_of_regex_patterns))
FEATURE_TRACEABILITY: dict[str, tuple[tuple[str, ...], tuple[tuple[int, tuple[str, ...]], ...]]] = {
    "F01": (
        ("docs/01-research-and-product-vision.md",),
        (
            (2, (r"\bSplitwise\b", r"\bTricount\b", r"\bSplid\b", r"\bSpliit\b")),
            (2, (r"\bFlatastic\b", r"\bFlatify\b", r"\bOurHome\b", r"\bNipto\b", r"\bTody\b", r"\bSweepy\b", r"\bDonetick\b")),
            (2, (r"\bGrocy\b", r"\bHomebox\b", r"\bActual\b", r"\bFirefly\s+III\b")),
            (2, (r"\bChoreOps\b", r"\bChore\s+Helper\b", r"\bBring!", r"\bEnergy\s+Dashboard\b", r"\bLock\s+Code\s+Manager\b")),
        ),
    ),
    "F02": (
        ("docs/01-research-and-product-vision.md", "README.md"),
        (
            (1, (r"v1\.0", r"\bMVP\b")),
            (1, (r"v1\.1",)),
            (1, (r"v2\.0",)),
            (1, (r"conflict|friction|roadmap|priorit",)),
        ),
    ),
    "F03": (
        ("docs/02-user-personas-ux-and-governance.md",),
        (
            (1, (r"head\s+tenant",)),
            (1, (r"low[- ]tech|casual",)),
            (1, (r"landlord",)),
            (1, (r"incoming|outgoing|move[- ]out",)),
            (1, (r"digest|kiosk|8098|external\s+portal",)),
        ),
    ),
    "F04": (
        ("docs/02-user-personas-ux-and-governance.md",),
        (
            (1, (r"anti[- ]surveillance|surveillance",)),
            (1, (r"coarse[- ]grained|opt[- ]in|symmetric",)),
            (1, (r"human[- ]confirmed|HITL|non[- ]punitive",)),
            (1, (r"CSCW|Aalborg|immutable\s+audit",)),
        ),
    ),
    "F05": (
        ("docs/02-user-personas-ux-and-governance.md",),
        (
            (2, (r"chore", r"skip|swap|away")),
            (2, (r"consumable", r"todo\.|Bought\s+It")),
            (1, (r"onboarding|offboarding",)),
            (2, (r"maintenance", r"house\s+rules|poll|calendar")),
        ),
    ),
    "F06": (
        ("docs/02-user-personas-ux-and-governance.md",),
        (
            (1, (r"wireframe|information\s+architecture",)),
            (1, (r"Ingress|mobile[- ]first",)),
            (1, (r"kiosk|wall[- ]tablet",)),
            (1, (r"onboarding\s+wizard|HITL|move[- ]out\s+settlement",)),
            (1, (r"iframe|safe[- ]area|2026\.8",)),
        ),
    ),
    "F07": (
        ("docs/03-ha-addon-platform-architecture.md", "specs/config.yaml", "specs/repository.yaml"),
        (
            (2, (r"aarch64", r"amd64")),
            (1, (r"S6[- ]Overlay|init:\s*false",)),
            (2, (r"panel_admin", r"ingress_stream")),
            (1, (r"app_config|watchdog|tmpfs",)),
            (2, (r"build\.yaml|codenotary", r"8\s*/\s*8|security\s+rating")),
        ),
    ),
    "F08": (
        ("docs/03-ha-addon-platform-architecture.md", "docs/04-security-privacy-and-auth.md", "specs/apparmor.txt"),
        (
            (1, (r"apparmor",)),
            (1, (r"non[- ]root|0600|options\.json",)),
            (2, (r"host_network", r"capabilit")),
        ),
    ),
    "F09": (
        ("docs/04-security-privacy-and-auth.md",),
        (
            (2, (r"8099", r"172\.30\.32\.2")),
            (2, (r"X-Remote-User-Id", r"config/auth/list")),
            (2, (r"8098", r"passkey|magic[- ]link|invite|auth_api|X-Supervisor-Token")),
            (4, (r"\badmin\b", r"\bmember\b", r"\bguest\b", r"\bformer_tenant\b")),
        ),
    ),
    "F10": (
        ("docs/03-ha-addon-platform-architecture.md", "docs/08-data-model-and-api-contracts.md"),
        (
            (2, (r"mqtt:want|MQTT\s+Discovery", r"sharehouse_hub")),
            (2, (r"sharehouse_bill_received", r"context\.user_id")),
            (1, (r"HACS|Companion\s+Integration",)),
            (1, (r"async_add_external_statistics|Energy\s+Dashboard|Assist|my\.home-assistant\.io",)),
        ),
    ),
    "F11": (
        ("docs/03-ha-addon-platform-architecture.md", "specs/config.yaml"),
        (
            (1, (r"HA\s+Green|Raspberry\s+Pi|RPi",)),
            (1, (r"120\s*MB|300\s*MB",)),
            (2, (r"""backup`?\s*[:=]\s*`?['"]?cold['"]?""", r"timeout")),
            (1, (r"""VACUUM\s+INTO|backup`?\s*[:=]\s*`?['"]?hot['"]?|\bWAL\b""",)),
        ),
    ),
    "F12": (
        ("docs/04-security-privacy-and-auth.md",),
        (
            (2, (r"AES-256-GCM", r"/data/vault\.db")),
            (1, (r"append[- ]only|AuditEvent",)),
            (1, (r"retention|TTL",)),
            (1, (r"STRIDE|threat\s+model",)),
        ),
    ),
    "F13": (
        ("docs/05-email-ingestion-and-bill-parsing.md",),
        (
            (3, (r"\bIMAP\b", r"UIDVALIDITY", r"\bIDLE\b")),
            (1, (r"Microsoft\s+Graph|Device\s+Code|messages/delta",)),
            (1, (r"Cloudflare\s+Email\s+Workers|HMAC",)),
            (2, (r"Gmail\s+API|historyId", r"7[- ]day|Testing")),
        ),
    ),
    "F14": (
        ("docs/05-email-ingestion-and-bill-parsing.md",),
        (
            (1, (r"SPF|DKIM|DMARC",)),
            (3, (r"pdfplumber", r"pikepdf", r"Tesseract|RapidOCR")),
            (1, (r"Ollama|YAML\s+template|Cloud\s+LLM",)),
            (1, (r"HITL|review\s+queue",)),
            (1, (r"PyMuPDF|AGPL",)),
        ),
    ),
    "F15": (
        ("docs/05-email-ingestion-and-bill-parsing.md", "specs/bill-extraction.schema.json", "specs/vendor-template-example.yaml"),
        (
            (3, (r"\bBPAY\b", r"bpay_biller_code|biller_code", r"\bcrn\b|bpay_crn")),
            (2, (r"\bNMI\b", r"\bMIRN\b")),
            (2, (r"\bGST\b", r"tax_cents|gst")),
            (1, (r"meter_read_type|estimated|actual",)),
            (1, (r"IBAN|EPC|QRR",)),
        ),
    ),
    "F16": (
        ("docs/05-email-ingestion-and-bill-parsing.md", "docs/04-security-privacy-and-auth.md"),
        (
            (2, (r"\bPII\b", r"redact")),
            (1, (r"reversible|ephemeral",)),
            (1, (r"BSB|IBAN|CRN|entity\s+dictionary|fail[- ]closed",)),
        ),
    ),
    "F17": (
        ("docs/06-financial-ledger-and-splitting-engine.md",),
        (
            (1, (r"double[- ]entry|JournalEntry|LedgerLine",)),
            (1, (r"64[- ]bit|integer|minor\s+unit|_cents",)),
            (3, (r"new_charges", r"previous_balance", r"payments_received")),
            (2, (r"arrears", r"double[- ]count|double[- ]charg")),
        ),
    ),
    "F18": (
        ("docs/06-financial-ledger-and-splitting-engine.md",),
        (
            (4, (r"prorat", r"absorb_by_active", r"charge_house_fund", r"charge_landlord")),
            (2, (r"Hamilton|largest[- ]remainder", r"cent_debt|tie[- ]breaker")),
            (1, (r"amended|credit\s+note|revers|dispute",)),
            (1, (r"debt\s+simplification|move[- ]out|settlement",)),
        ),
    ),
    "F19": (
        ("docs/07-australian-banking-and-reconciliation.md",),
        (
            (5, (r"Up\s+Bank", r"CommBank|\bCBA\b", r"\bNAB\b", r"\bANZ\b", r"\bWestpac\b")),
            (2, (r"\bMacquarie\b", r"\bING\b", r"\bubank\b", r"\bWise\b", r"\bRevolut\b")),
            (3, (r"\bPlaid\b", r"\bGoCardless\b", r"\bAkahu\b|\bFrollo\b|\bBuxfer\b")),
        ),
    ),
    "F20": (
        ("docs/07-australian-banking-and-reconciliation.md",),
        (
            (3, (r"\bCDR\b|Open\s+Banking", r"ACCC|OAIC", r"\bADR\b")),
            (4, (r"\bBankSync\b", r"\bRedbark\b", r"\bPocketSmith\b", r"\bSimpleFIN\b")),
            (1, (r"Rule\s+4\.14|12[- ]month|consent\s+renewal",)),
        ),
    ),
    "F21": (
        ("docs/07-australian-banking-and-reconciliation.md",),
        (
            (3, (r"Up\s+Bank", r"HMAC|webhook", r"TRANSACTION_CREATED|TRANSACTION_SETTLED")),
            (3, (r"\bHELD\b", r"\bSETTLED\b", r"%2B|timezone")),
            (1, (r"Essentials\s+Saver|2Up|dedicated\s+house\s+account",)),
        ),
    ),
    "F22": (
        ("docs/07-australian-banking-and-reconciliation.md",),
        (
            (3, (r"\bOFX\b", r"\bCSV\b", r"running[-_ ]balance")),
            (2, (r"\bDKIM\b", r"Westpac|NAB|St\.?\s*George")),
            (1, (r"last_notification|Shortcuts",)),
            (3, (r"ePayments\s+Code", r"12\.2", r"screen[- ]?scrap")),
        ),
    ),
    "F23": (
        ("docs/07-australian-banking-and-reconciliation.md", "specs/bank-transaction-event.schema.json"),
        (
            (2, (r"BankTransactionEvent", r"dedup_hash")),
            (1, (r"±\s*3|\+/-\s*3|3[- ]day",)),
            (2, (r"Osko|PayID", r"280|subset[- ]sum|lump[- ]sum")),
            (2, (r"\bBPAY\b", r"PayTo|Direct\s+Debit")),
            (2, (r"PRIVATE_QUARANTINE", r"SHARED_HOUSE")),
        ),
    ),
    "F24": (
        ("docs/08-data-model-and-api-contracts.md", "specs/schema.sql"),
        (
            (2, (r"CREATE\s+TABLE", r"\bWAL\b")),
            (3, (r"journal_entries", r"ledger_lines|journal_lines|ledger_entry_lines", r"\bbills?\b|extracted_bills|invoices")),
            (2, (r"bank_transactions|bank_transaction_events", r"reconcil")),
            (2, (r"chores|chore_", r"consumables|maintenance|polls")),
            (2, (r"TRIGGER", r"audit")),
        ),
    ),
    "F25": (
        ("docs/08-data-model-and-api-contracts.md", "specs/openapi.yaml"),
        (
            (2, (r"3\.1", r"/api/v1")),
            (1, (r"webhook",)),
            (2, (r"\bMQTT\b", r"sharehouse_hub")),
            (2, (r"X-Ingress-Path", r"SH_")),
        ),
    ),
    "F26": (
        ("docs/09-implementation-roadmap-and-testing-plan.md",),
        (
            (3, (r"v1\.0", r"v1\.1", r"v2\.0")),
            (1, (r"risk\s+register|mitigation",)),
            (1, (r"HA\s+Green|RPi|benchmark",)),
            (1, (r"\bCI\b|pytest|verification",)),
        ),
    ),
}


@pytest.mark.parametrize("feature_id", sorted(FEATURE_TRACEABILITY.keys()))
def test_scenario6_full_feature_inventory_traceability(
    workspace_root: Path, feature_id: str
) -> None:
    assigned_files, concept_groups = FEATURE_TRACEABILITY[feature_id]
    combined_chunks: list[str] = []

    for rel_path in assigned_files:
        path = workspace_root / rel_path
        assert path.exists(), f"{feature_id}: assigned deliverable missing: {path}"
        text = path.read_text(encoding="utf-8")
        if rel_path.startswith("docs/"):
            non_ws_len = len(re.sub(r"\s+", "", text))
            non_empty_lines = sum(1 for ln in text.splitlines() if ln.strip())
            assert non_ws_len >= 2000 or non_empty_lines >= 30, (
                f"{feature_id}: {rel_path} lacks substantive content (non_ws={non_ws_len}, lines={non_empty_lines})"
            )
        combined_chunks.append(text)

    corpus = "\n".join(combined_chunks)
    missing_groups: list[str] = []
    for idx, (min_matches, patterns) in enumerate(concept_groups, start=1):
        matched = [p for p in patterns if re.search(p, corpus, re.IGNORECASE)]
        if len(matched) < min_matches:
            missing_groups.append(
                f"group #{idx} (matched {len(matched)}/{min_matches} of {patterns})"
            )

    assert not missing_groups, (
        f"Feature {feature_id} incomplete across {assigned_files}: missing {missing_groups}"
    )
