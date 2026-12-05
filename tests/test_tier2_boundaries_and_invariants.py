"""Tier 2: Boundary validation, SQLite constraint runtime enforcement, financial invariants & prohibitions.

Opaque-box tests derived strictly from ORIGINAL_REQUEST.md and PROJECT.md.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import re
import sqlite3
import uuid
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.tier2

_REQUIRED_DELIVERABLES: tuple[str, ...] = (
    "README.md",
    "docs/01-research-and-product-vision.md",
    "docs/02-user-personas-ux-and-governance.md",
    "docs/03-ha-addon-platform-architecture.md",
    "docs/04-security-privacy-and-auth.md",
    "docs/05-email-ingestion-and-bill-parsing.md",
    "docs/06-financial-ledger-and-splitting-engine.md",
    "docs/07-australian-banking-and-reconciliation.md",
    "docs/08-data-model-and-api-contracts.md",
    "docs/09-implementation-roadmap-and-testing-plan.md",
    "specs/config.yaml",
    "specs/apparmor.txt",
    "specs/repository.yaml",
    "specs/bill-extraction.schema.json",
    "specs/vendor-template-example.yaml",
    "specs/bank-transaction-event.schema.json",
    "specs/schema.sql",
    "specs/openapi.yaml",
)


# ---------------------------------------------------------------------------
# Group 2.1 — bill-extraction.schema.json Negative & Boundary Cases
# ---------------------------------------------------------------------------


def test_bill_schema_rejects_missing_required_fields(
    bill_extraction_schema: dict[str, Any], e2e: Any
) -> None:
    base = e2e.make_valid_bill_payload(bill_extraction_schema)
    core_required = [
        f for f in e2e.BILL_REQUIRED_FIELDS if f not in {"utility_identifiers", "usage"}
    ]
    cases = []
    for field in core_required:
        mut = copy.deepcopy(base)
        del mut[field]
        cases.append((field, mut))

    results = e2e.validate_json_schema_batch([c[1] for c in cases], bill_extraction_schema)
    for (field, _), errs in zip(cases, results):
        assert errs, f"bill-extraction.schema.json failed to reject missing required field {field!r}"


def test_bill_schema_rejects_float_monetary_values(
    bill_extraction_schema: dict[str, Any], e2e: Any
) -> None:
    base = e2e.make_valid_bill_payload(bill_extraction_schema)
    float_cases = [
        ("new_charges_cents", 123.45),
        ("previous_balance_cents", 0.5),
        ("payments_received_cents", 10.1),
        ("adjustments_credits_cents", -1.5),
        ("tax_cents", 9.99),
        ("total_amount_due_cents", 100.01),
    ]
    instances = [dict(base, **{k: v}) for k, v in float_cases]
    results = e2e.validate_json_schema_batch(instances, bill_extraction_schema)
    for (field, val), errs in zip(float_cases, results):
        assert errs, f"bill-extraction.schema.json failed to reject float {field}={val!r}"


def test_bill_schema_rejects_negative_tax_allows_zero_gst(
    bill_extraction_schema: dict[str, Any], e2e: Any
) -> None:
    neg_tax = e2e.make_valid_bill_payload(bill_extraction_schema, tax_cents=-1)
    zero_tax = e2e.make_valid_bill_payload(
        bill_extraction_schema, category="water", tax_cents=0
    )
    neg_errs, zero_errs = e2e.validate_json_schema_batch(
        [neg_tax, zero_tax], bill_extraction_schema
    )
    assert neg_errs, "bill-extraction.schema.json must reject negative tax_cents (-1)"
    assert zero_errs == [], f"bill-extraction.schema.json must accept GST-free tax_cents=0: {zero_errs}"


def test_bill_schema_rejects_invalid_enums_confidence_currency_and_dates(
    bill_extraction_schema: dict[str, Any], e2e: Any
) -> None:
    base = e2e.make_valid_bill_payload(bill_extraction_schema)

    def _mut(**kw: Any) -> dict[str, Any]:
        obj = copy.deepcopy(base)
        obj.update(kw)
        return obj

    bad_pay_ref = copy.deepcopy(base)
    bad_pay_ref["payment_refs"]["bpay_crn_type"] = "dynamic"

    bad_unit = copy.deepcopy(base)
    bad_unit["usage"]["unit"] = "BTU"

    invalid_cases: list[tuple[str, dict[str, Any]]] = [
        ("category=crypto", _mut(category="crypto")),
        ("meter_read_type=guessed", _mut(meter_read_type="guessed")),
        ("payment_method=cash", _mut(payment_method="cash")),
        ("extraction_tier=magic", _mut(extraction_tier="magic")),
        ("validation_status=UNKNOWN", _mut(validation_status="UNKNOWN")),
        ("payment_refs.bpay_crn_type=dynamic", bad_pay_ref),
        ("usage.unit=BTU", bad_unit),
        ("confidence_score=-0.01", _mut(confidence_score=-0.01)),
        ("confidence_score=1.01", _mut(confidence_score=1.01)),
        ("confidence_score='0.9'", _mut(confidence_score="0.9")),
        ("currency='AU'", _mut(currency="AU")),
        ("currency='123'", _mut(currency="123")),
        ("issue_date='not-a-date'", _mut(issue_date="not-a-date")),
        ("due_date='31/12/2026'", _mut(due_date="31/12/2026")),
        ("new_charges_cents='123.45'", _mut(new_charges_cents="123.45")),
        ("new_charges_cents=None", _mut(new_charges_cents=None)),
    ]

    results = e2e.validate_json_schema_batch([c[1] for c in invalid_cases], bill_extraction_schema)
    for (label, _), errs in zip(invalid_cases, results):
        assert errs, f"bill-extraction.schema.json failed to reject invalid case: {label}"


def test_bill_schema_accepts_credit_note_zero_bill_and_boundary_values(
    bill_extraction_schema: dict[str, Any], e2e: Any
) -> None:
    valid_boundaries = [
        # Negative solar feed-in credit note
        e2e.make_valid_bill_payload(
            bill_extraction_schema,
            new_charges_cents=0,
            adjustments_credits_cents=-5000,
            tax_cents=0,
            total_amount_due_cents=-5000,
        ),
        # Negative previous_balance (prior overpayment credit)
        e2e.make_valid_bill_payload(
            bill_extraction_schema,
            previous_balance_cents=-2500,
            new_charges_cents=10000,
            tax_cents=909,
            total_amount_due_cents=7500,
        ),
        # $0.00 bill with confidence boundary 0.0 and variable BPAY CRN
        e2e.make_valid_bill_payload(
            bill_extraction_schema,
            new_charges_cents=0,
            tax_cents=0,
            total_amount_due_cents=0,
            confidence_score=0.0,
            payment_refs={"bpay_biller_code": "16535", "bpay_crn": "999888777", "bpay_crn_type": "variable"},
        ),
        # Confidence boundary 1.0
        e2e.make_valid_bill_payload(bill_extraction_schema, confidence_score=1.0),
    ]
    results = e2e.validate_json_schema_batch(valid_boundaries, bill_extraction_schema)
    for idx, errs in enumerate(results, start=1):
        assert errs == [], f"Valid bill boundary payload #{idx} rejected: {errs}"


# ---------------------------------------------------------------------------
# Group 2.2 — bank-transaction-event.schema.json Negative & Boundary Cases
# ---------------------------------------------------------------------------


def test_bank_schema_rejects_missing_required_fields(
    bank_tx_event_schema: dict[str, Any], e2e: Any
) -> None:
    base = e2e.make_valid_bank_event_payload(bank_tx_event_schema)
    cases = []
    for field in e2e.BANK_REQUIRED_FIELDS:
        mut = copy.deepcopy(base)
        del mut[field]
        cases.append((field, mut))

    results = e2e.validate_json_schema_batch([c[1] for c in cases], bank_tx_event_schema)
    for (field, _), errs in zip(cases, results):
        assert errs, f"bank-transaction-event.schema.json failed to reject missing field {field!r}"


def test_bank_schema_rejects_invalid_amounts_adapters_enums_and_formats(
    bank_tx_event_schema: dict[str, Any], e2e: Any
) -> None:
    base = e2e.make_valid_bank_event_payload(bank_tx_event_schema)

    def _mut(**kw: Any) -> dict[str, Any]:
        obj = copy.deepcopy(base)
        obj.update(kw)
        return obj

    invalid_cases: list[tuple[str, dict[str, Any]]] = [
        ("amount_cents=0", _mut(amount_cents=0)),
        ("amount_cents=-100", _mut(amount_cents=-100)),
        ("amount_cents=42.50", _mut(amount_cents=42.50)),
        ("running_balance_cents=125.50", _mut(running_balance_cents=125.50)),
        ("source_adapter=screen_scraper", _mut(source_adapter="screen_scraper")),
        ("source_adapter=plaid", _mut(source_adapter="plaid")),
        ("source_adapter=gocardless", _mut(source_adapter="gocardless")),
        ("source_adapter=akahu", _mut(source_adapter="akahu")),
        ("source_adapter=buxfer", _mut(source_adapter="buxfer")),
        ("source_adapter=frollo", _mut(source_adapter="frollo")),
        ("trust_level=trusted_magic", _mut(trust_level="trusted_magic")),
        ("status=CONFIRMED", _mut(status="CONFIRMED")),
        ("direction=outbound", _mut(direction="outbound")),
        ("payment_rail=crypto_wire", _mut(payment_rail="crypto_wire")),
        ("visibility_scope=PUBLIC", _mut(visibility_scope="PUBLIC")),
        ("event_id='not-a-uuid'", _mut(event_id="not-a-uuid")),
        ("occurred_at='2026-13-45T99:00:00Z'", _mut(occurred_at="2026-13-45T99:00:00Z")),
        ("occurred_at='2026-03-01' (no time/TZ)", _mut(occurred_at="2026-03-01")),
        ("occurred_at='2026-03-01T12:00:00' (missing TZ)", _mut(occurred_at="2026-03-01T12:00:00")),
        ("dedup_hash='not-sha256'", _mut(dedup_hash="not-sha256")),
        ("dedup_hash='z'*64", _mut(dedup_hash="z" * 64)),
        ("currency='AU'", _mut(currency="AU")),
        ("currency='123'", _mut(currency="123")),
    ]

    results = e2e.validate_json_schema_batch([c[1] for c in invalid_cases], bank_tx_event_schema)
    for (label, _), errs in zip(invalid_cases, results):
        assert errs, f"bank-transaction-event.schema.json failed to reject invalid case: {label}"


def test_bank_schema_accepts_280_char_osko_memo_nullables_and_private_quarantine(
    bank_tx_event_schema: dict[str, Any], e2e: Any
) -> None:
    memo_280 = ("NPP Osko settlement reference " + "X" * 260)[:280]
    assert len(memo_280) == 280

    valid_cases = [
        e2e.make_valid_bank_event_payload(
            bank_tx_event_schema,
            amount_cents=1,
            description=memo_280,
            external_tx_id=None,
            settled_at=None,
            running_balance_cents=None,
            counterparty_name=None,
            bpay_biller_code=None,
            bpay_crn=None,
            osko_reference=None,
            visibility_scope="PRIVATE_QUARANTINE",
        ),
        e2e.make_valid_bank_event_payload(
            bank_tx_event_schema,
            event_id=str(uuid.uuid4()),
            dedup_hash=hashlib.sha256(b"overdraft-balance").hexdigest(),
            running_balance_cents=-50000,
            visibility_scope="PRIVATE_QUARANTINE",
        ),
    ]
    results = e2e.validate_json_schema_batch(valid_cases, bank_tx_event_schema)
    for idx, errs in enumerate(results, start=1):
        assert errs == [], f"Valid bank boundary payload #{idx} rejected: {errs}"


# ---------------------------------------------------------------------------
# Group 2.3 — SQLite DDL Constraint & Runtime Enforcement (specs/schema.sql)
# ---------------------------------------------------------------------------


def test_sqlite_rbac_role_check_enforced(sqlite_mem_db: sqlite3.Connection, e2e: Any) -> None:
    res_tbl = e2e.find_table(sqlite_mem_db, ["residents", "users", "housemates", "members"], [r"resident"])
    assert res_tbl is not None, "residents table missing in specs/schema.sql"
    role_col = e2e.find_column(sqlite_mem_db, res_tbl, ["role", "rbac_role"], [r"role"])
    assert role_col is not None, f"role column missing on {res_tbl}"

    for valid_role in sorted(e2e.RBAC_ROLES):
        e2e.insert_minimal_row(sqlite_mem_db, res_tbl, overrides={role_col: valid_role})

    for bad_role in ("superadmin", "owner", "root", ""):
        with pytest.raises(sqlite3.IntegrityError):
            e2e.insert_minimal_row(sqlite_mem_db, res_tbl, overrides={role_col: bad_role})


def test_sqlite_foreign_keys_enforced(sqlite_mem_db: sqlite3.Connection, e2e: Any) -> None:
    checked = 0
    for logical, cands, pats in (
        ("occupancies", ["occupancies", "resident_occupancies", "tenancies", "room_occupancies"], [r"occupanc|tenanc"]),
        ("ledger_lines", ["ledger_lines", "journal_lines", "ledger_entry_lines"], [r"ledger_line|journal_line"]),
    ):
        tbl = e2e.find_table(sqlite_mem_db, cands, pats)
        assert tbl is not None, f"{logical} table missing in specs/schema.sql"
        fks = e2e.table_foreign_keys(sqlite_mem_db, tbl)
        assert fks, f"{tbl} must declare at least one FOREIGN KEY constraint"
        fk = fks[0]
        col_info = {c["name"]: c for c in e2e.table_columns(sqlite_mem_db, tbl)}
        fk_col_type = col_info[fk["from"]]["type"]
        bad_fk_val: Any = 999_999_999 if "INT" in fk_col_type else "nonexistent-parent-uuid-9999"

        overrides: dict[str, Any] = {fk["from"]: bad_fk_val}
        if logical == "ledger_lines":
            debit_col = e2e.find_column(sqlite_mem_db, tbl, ["debit_cents", "debit_amount_cents"], [r"debit.*cents"])
            credit_col = e2e.find_column(sqlite_mem_db, tbl, ["credit_cents", "credit_amount_cents"], [r"credit.*cents"])
            if debit_col and debit_col != fk["from"]:
                overrides[debit_col] = 100
            if credit_col and credit_col != fk["from"]:
                overrides[credit_col] = 0
        elif logical == "occupancies":
            start_col = e2e.find_column(sqlite_mem_db, tbl, ["start_date", "move_in_date", "from_date"], [r"start.*date|move_in"])
            end_col = e2e.find_column(sqlite_mem_db, tbl, ["end_date", "move_out_date", "to_date"], [r"end.*date|move_out"])
            if start_col and start_col != fk["from"]:
                overrides[start_col] = "2026-04-01"
            if end_col and end_col != fk["from"]:
                overrides[end_col] = "2026-06-30"

        with pytest.raises(sqlite3.IntegrityError) as exc_info:
            e2e.insert_minimal_row(sqlite_mem_db, tbl, overrides=overrides)
        assert "foreign key" in str(exc_info.value).lower(), (
            f"Expected FOREIGN KEY IntegrityError on {tbl}.{fk['from']}, got: {exc_info.value}"
        )
        checked += 1
    assert checked == 2


def test_sqlite_audit_log_immutability_and_preservation(sqlite_mem_db: sqlite3.Connection, e2e: Any) -> None:
    audit_tbl = e2e.find_table(sqlite_mem_db, ["audit_events", "audit_log", "audit_logs"], [r"audit"])
    assert audit_tbl is not None, "Audit log table missing"

    pk = e2e.insert_minimal_row(sqlite_mem_db, audit_tbl)
    cols = e2e.table_columns(sqlite_mem_db, audit_tbl)
    pk_col = next((c["name"] for c in cols if c["pk"] == 1), "rowid")
    target_col = next((c["name"] for c in cols if c["pk"] == 0), pk_col)

    before = sqlite_mem_db.execute(
        f'SELECT * FROM "{audit_tbl}" WHERE "{pk_col}" = ?', (pk,)
    ).fetchone()
    assert before is not None

    with pytest.raises(sqlite3.Error) as exc_upd:
        sqlite_mem_db.execute(
            f'UPDATE "{audit_tbl}" SET "{target_col}" = "{target_col}" WHERE "{pk_col}" = ?',
            (pk,),
        )
    assert "foreign key" not in str(exc_upd.value).lower(), (
        f"Audit UPDATE failed due to FK constraint instead of BEFORE UPDATE trigger: {exc_upd.value}"
    )
    with pytest.raises(sqlite3.Error):
        sqlite_mem_db.execute(f'DELETE FROM "{audit_tbl}" WHERE "{pk_col}" = ?', (pk,))

    after = sqlite_mem_db.execute(
        f'SELECT * FROM "{audit_tbl}" WHERE "{pk_col}" = ?', (pk,)
    ).fetchone()
    assert after == before, "Audit log row must remain completely intact after rejected UPDATE/DELETE"


def test_sqlite_bank_tx_dedup_uniqueness_privacy_and_positive_amount(
    sqlite_mem_db: sqlite3.Connection, e2e: Any
) -> None:
    bt_tbl = e2e.find_table(sqlite_mem_db, ["bank_transactions", "bank_transaction_events"], [r"bank_transaction"])
    assert bt_tbl is not None, "bank_transactions table missing"

    cols_by_name = {c["name"]: c for c in e2e.table_columns(sqlite_mem_db, bt_tbl)}
    dedup_col = e2e.find_column(sqlite_mem_db, bt_tbl, ["dedup_hash"], [r"dedup.*hash"])
    vis_col = e2e.find_column(sqlite_mem_db, bt_tbl, ["visibility_scope"], [r"visibility"])
    amt_col = e2e.find_column(sqlite_mem_db, bt_tbl, ["amount_cents"], [r"amount_cents"])
    assert dedup_col and vis_col and amt_col, (
        f"{bt_tbl} missing contracted columns: dedup={dedup_col}, vis={vis_col}, amt={amt_col}"
    )

    # 1. dedup_hash uniqueness
    dup_hash = hashlib.sha256(b"duplicate-bank-tx-check").hexdigest()
    e2e.insert_minimal_row(sqlite_mem_db, bt_tbl, overrides={dedup_col: dup_hash, amt_col: 1500})
    with pytest.raises(sqlite3.IntegrityError):
        e2e.insert_minimal_row(sqlite_mem_db, bt_tbl, overrides={dedup_col: dup_hash, amt_col: 1500})

    # 2. Fail-closed visibility_scope default == PRIVATE_QUARANTINE (or NOT NULL rejecting omission)
    vis_meta = cols_by_name[vis_col]
    if vis_meta["dflt_value"] is not None:
        pk = e2e.insert_minimal_row(
            sqlite_mem_db, bt_tbl, overrides={amt_col: 550}, omit_columns=[vis_col]
        )
        pk_col = next((c["name"] for c in cols_by_name.values() if c["pk"] == 1), "rowid")
        stored_vis = sqlite_mem_db.execute(
            f'SELECT "{vis_col}" FROM "{bt_tbl}" WHERE "{pk_col}" = ?', (pk,)
        ).fetchone()[0]
        assert stored_vis == "PRIVATE_QUARANTINE", (
            f"bank_transactions.{vis_col} MUST default fail-closed to 'PRIVATE_QUARANTINE', got {stored_vis!r}"
        )
    else:
        assert vis_meta["notnull"], f"bank_transactions.{vis_col} has no default and must be NOT NULL"
        with pytest.raises(sqlite3.IntegrityError):
            e2e.insert_minimal_row(
                sqlite_mem_db, bt_tbl, overrides={amt_col: 550}, omit_columns=[vis_col]
            )

    # Invalid visibility_scope rejected
    with pytest.raises(sqlite3.IntegrityError):
        e2e.insert_minimal_row(
            sqlite_mem_db, bt_tbl, overrides={vis_col: "PUBLIC", amt_col: 550}
        )

    # 3. Positive amount_cents check (> 0)
    for bad_amt in (0, -100):
        with pytest.raises(sqlite3.IntegrityError):
            e2e.insert_minimal_row(sqlite_mem_db, bt_tbl, overrides={amt_col: bad_amt})


def test_sqlite_email_dedup_unique_constraint_present(
    sqlite_mem_db: sqlite3.Connection, e2e: Any
) -> None:
    email_tbl = e2e.find_table(sqlite_mem_db, ["ingested_emails", "emails", "email_messages"], [r"ingested_email|email_message"])
    assert email_tbl is not None, "ingested_emails table missing in specs/schema.sql"
    # Excludes SQLite PK autoindexes (origin='pk') so only real UNIQUE constraints/indexes count
    uniques = e2e.table_unique_indexes(sqlite_mem_db, email_tbl)
    assert bool(uniques), (
        f"{email_tbl} must define at least one non-PK UNIQUE constraint/index for email deduplication"
    )


def test_sqlite_ledger_posted_immutability(sqlite_mem_db: sqlite3.Connection, e2e: Any) -> None:
    info = e2e.resolve_ledger_schema(sqlite_mem_db)
    je_tbl = info["je_tbl"]
    ll_tbl = info["ll_tbl"]

    raise_re = re.compile(r"\bRAISE\s*\(\s*(ABORT|FAIL|ROLLBACK)", re.IGNORECASE)
    for tbl in (je_tbl, ll_tbl):
        trigs = e2e.table_triggers(sqlite_mem_db, tbl)
        has_upd = any(
            re.search(r"\bBEFORE\s+UPDATE\b", t["sql"], re.IGNORECASE) and raise_re.search(t["sql"])
            for t in trigs
        )
        has_del = any(
            re.search(r"\bBEFORE\s+DELETE\b", t["sql"], re.IGNORECASE) and raise_re.search(t["sql"])
            for t in trigs
        )
        assert has_upd, f"Table {tbl} missing BEFORE UPDATE RAISE(...) immutability trigger"
        assert has_del, f"Table {tbl} missing BEFORE DELETE RAISE(...) immutability trigger"

    ll_trigs = e2e.table_triggers(sqlite_mem_db, ll_tbl)
    has_ll_ins = any(
        re.search(r"\b(?:BEFORE|AFTER)\s+INSERT\b", t["sql"], re.IGNORECASE)
        and raise_re.search(t["sql"])
        for t in ll_trigs
    )
    assert has_ll_ins, (
        f"Table {ll_tbl} missing BEFORE/AFTER INSERT RAISE(...) immutability trigger "
        f"to prevent inserting lines into already-posted {je_tbl}"
    )

    # Live immutability check: post a balanced entry, then prove self-assignment UPDATE, DELETE & extra INSERT fail
    je_id, line_ids = e2e.post_journal_entry(
        sqlite_mem_db,
        info,
        "Immutability check entry",
        [
            ("expense:immutability_test", 10000, 0, None),
            ("asset:house_bank_test", 0, 10000, None),
        ],
        finalize=True,
    )
    je_mut_col = info["je_desc_col"] or next(
        (c["name"] for c in e2e.table_columns(sqlite_mem_db, je_tbl) if c["pk"] == 0),
        info["je_pk"],
    )

    with pytest.raises(sqlite3.Error) as exc_je_upd:
        sqlite_mem_db.execute(
            f'UPDATE "{je_tbl}" SET "{je_mut_col}" = "{je_mut_col}" WHERE "{info["je_pk"]}" = ?',
            (je_id,),
        )
    assert "foreign key" not in str(exc_je_upd.value).lower(), (
        f"Posted {je_tbl} UPDATE failed due to FK instead of BEFORE UPDATE trigger: {exc_je_upd.value}"
    )
    with pytest.raises(sqlite3.Error) as exc_je_del:
        sqlite_mem_db.execute(f'DELETE FROM "{je_tbl}" WHERE "{info["je_pk"]}" = ?', (je_id,))
    assert "foreign key" not in str(exc_je_del.value).lower(), (
        f"Posted {je_tbl} DELETE failed due to FK instead of BEFORE DELETE trigger: {exc_je_del.value}"
    )

    with pytest.raises(sqlite3.Error) as exc_ll_upd:
        sqlite_mem_db.execute(
            f'UPDATE "{ll_tbl}" SET "{info["debit_col"]}" = "{info["debit_col"]}" WHERE "{info["ll_pk"]}" = ?',
            (line_ids[0],),
        )
    assert "foreign key" not in str(exc_ll_upd.value).lower(), (
        f"Posted {ll_tbl} UPDATE failed due to FK instead of BEFORE UPDATE trigger: {exc_ll_upd.value}"
    )
    with pytest.raises(sqlite3.Error):
        sqlite_mem_db.execute(f'DELETE FROM "{ll_tbl}" WHERE "{info["ll_pk"]}" = ?', (line_ids[0],))

    # Inserting an extra unbalanced ledger line into an already-posted journal entry MUST fail
    extra_acct = e2e.ensure_account_ref(sqlite_mem_db, info, "expense:immutability_extra_insert_test")
    ll_ins_overrides: dict[str, Any] = {
        info["ll_je_fk"]: je_id,
        info["debit_col"]: 50000,
        info["credit_col"]: 0,
        info["acct_col"]: extra_acct,
    }
    with pytest.raises(sqlite3.Error) as exc_ll_ins:
        e2e.insert_minimal_row(sqlite_mem_db, ll_tbl, overrides=ll_ins_overrides)
    assert "foreign key" not in str(exc_ll_ins.value).lower(), (
        f"Inserting into already-posted {ll_tbl} failed due to FK instead of INSERT immutability trigger: {exc_ll_ins.value}"
    )


def test_sqlite_ledger_double_entry_balance_enforced_at_db_level(
    sqlite_mem_db: sqlite3.Connection, e2e: Any
) -> None:
    info = e2e.resolve_ledger_schema(sqlite_mem_db)
    assert info["post_mode"] is not None, (
        f"{info['je_tbl']} must support a draft->posted transition (status, is_posted, or posted_at) "
        f"so SQLite can enforce SUM(debit_cents) == SUM(credit_cents) at the DB level per Contract #4"
    )

    # 1-line unbalanced draft entry (debit=10000, credit=0) MUST fail when finalized/posted
    je_bad, _ = e2e.post_journal_entry(
        sqlite_mem_db,
        info,
        "Unbalanced DB balance test",
        [("expense:unbalanced_test", 10000, 0, None)],
        finalize=False,
    )
    with pytest.raises(sqlite3.Error) as exc_bal:
        e2e.finalize_journal_entry(sqlite_mem_db, info, je_bad)
    assert "foreign key" not in str(exc_bal.value).lower(), (
        f"Unbalanced journal entry failed due to FK instead of balance trigger: {exc_bal.value}"
    )

    # 2-line unbalanced draft entry (debit=10000, credit=9999) MUST also fail when finalized/posted
    je_bad2, _ = e2e.post_journal_entry(
        sqlite_mem_db,
        info,
        "Two-line unbalanced DB balance test",
        [
            ("expense:unbalanced_2line_test", 10000, 0, None),
            ("asset:unbalanced_2line_bank", 0, 9999, None),
        ],
        finalize=False,
    )
    with pytest.raises(sqlite3.Error) as exc_bal2:
        e2e.finalize_journal_entry(sqlite_mem_db, info, je_bad2)
    assert "foreign key" not in str(exc_bal2.value).lower(), (
        f"Two-line unbalanced journal entry failed due to FK instead of balance trigger: {exc_bal2.value}"
    )

    # Balanced entry (debit=10000, credit=10000) MUST finalize cleanly
    je_ok, _ = e2e.post_journal_entry(
        sqlite_mem_db,
        info,
        "Balanced DB balance test",
        [
            ("expense:balanced_test", 10000, 0, None),
            ("asset:balanced_bank_test", 0, 10000, None),
        ],
        finalize=True,
    )
    assert je_ok is not None


# ---------------------------------------------------------------------------
# Group 2.4 — Financial, Proration, Rounding & Bank Dedup Invariants
# ---------------------------------------------------------------------------


def test_arrears_anti_double_counting_invariant(docs_dir: Path) -> None:
    scenarios = [
        # (prev_bal, payments, new_charges, adj_credits, expected_total, expected_principal)
        (0, 0, 15000, 0, 15000, 15000),              # clean
        (12000, 0, 18500, 0, 30500, 18500),          # carried-over arrears
        (15000, 5000, 10000, 0, 20000, 10000),       # partial payment + arrears
        (-2500, 0, 10000, 0, 7500, 10000),           # prior overpayment credit
        (0, 0, 0, -4500, -4500, -4500),              # solar feed-in credit note
    ]
    for prev_b, pay_r, new_c, adj_c, exp_total, exp_prin in scenarios:
        assert prev_b - pay_r + new_c + adj_c == exp_total
        assert new_c + adj_c == exp_prin

    doc6 = docs_dir / "06-financial-ledger-and-splitting-engine.md"
    assert doc6.exists(), f"Missing {doc6}"
    text = doc6.read_text(encoding="utf-8")
    assert "previous_balance" in text and "new_charges" in text and "total_amount_due" in text, (
        "docs/06 must document arrears formula distinguishing new_charges from previous_balance/total_amount_due"
    )
    assert re.search(r"double[- ]?(count|charg)", text, re.IGNORECASE), (
        "docs/06 must explicitly address arrears anti-double-counting protection"
    )


def test_hamilton_largest_remainder_and_12_month_zero_bias(
    docs_dir: Path, sqlite_mem_db: sqlite3.Connection, e2e: Any
) -> None:
    # Bind to docs/06 deliverable (Contract #4 & F18)
    doc6 = docs_dir / "06-financial-ledger-and-splitting-engine.md"
    assert doc6.exists(), f"Missing {doc6}"
    doc6_text = doc6.read_text(encoding="utf-8")
    assert re.search(r"Hamilton|largest[- ]remainder", doc6_text, re.IGNORECASE), (
        "docs/06 must specify Hamilton (Largest Remainder) rounding method"
    )
    assert re.search(r"cent_debt|tie[- ]breaker", doc6_text, re.IGNORECASE), (
        "docs/06 must specify persisted rotating cent_debt tie-breaker"
    )
    assert re.search(r"(12[- ]month|zero\s+(?:rounding\s+)?(?:bias|drift)|converge)", doc6_text, re.IGNORECASE), (
        "docs/06 must document 12-month zero rounding bias convergence"
    )

    # Bind to specs/schema.sql: verify integer cent_debt storage persists exact integer updates
    cent_debt_tbl = e2e.find_table(
        sqlite_mem_db,
        ["cent_debt_counters", "cent_debts", "rounding_balances", "resident_cent_debt"],
        [r"cent_debt|rounding"],
    )
    if cent_debt_tbl is not None:
        debt_tbl = cent_debt_tbl
        debt_col = e2e.find_column(
            sqlite_mem_db,
            debt_tbl,
            ["cent_debt_micro_units", "balance_micro_units", "debt_micro_units", "cent_debt_micro", "cent_debt"],
            [r"cent_debt|micro_unit|debt|balance"],
        )
    else:
        debt_tbl = e2e.find_table(sqlite_mem_db, ["residents", "users", "housemates", "members"], [r"resident"])
        assert debt_tbl is not None, "Neither cent_debt table nor residents table found in specs/schema.sql"
        debt_col = e2e.find_column(
            sqlite_mem_db,
            debt_tbl,
            ["cent_debt_micro_units", "cent_debt_micro", "cent_debt"],
            [r"cent_debt"],
        )
    assert debt_col is not None, f"Integer cent_debt column missing on {debt_tbl}"
    debt_cols = e2e.table_columns(sqlite_mem_db, debt_tbl)
    debt_col_meta = next(c for c in debt_cols if c["name"] == debt_col)
    assert "INT" in debt_col_meta["type"], (
        f"{debt_tbl}.{debt_col} must have integer affinity, got {debt_col_meta['type']!r}"
    )

    pk_cols = [c["name"] for c in debt_cols if c["pk"] > 0]
    row_pk = e2e.insert_minimal_row(sqlite_mem_db, debt_tbl, overrides={debt_col: 333333})
    if len(pk_cols) == 1:
        stored_mid = sqlite_mem_db.execute(
            f'SELECT "{debt_col}" FROM "{debt_tbl}" WHERE "{pk_cols[0]}" = ?', (row_pk,)
        ).fetchone()[0]
        assert stored_mid == 333333 and type(stored_mid) is int
        sqlite_mem_db.execute(
            f'UPDATE "{debt_tbl}" SET "{debt_col}" = 0 WHERE "{pk_cols[0]}" = ?', (row_pk,)
        )
        stored_zero = sqlite_mem_db.execute(
            f'SELECT "{debt_col}" FROM "{debt_tbl}" WHERE "{pk_cols[0]}" = ?', (row_pk,)
        ).fetchone()[0]
    else:
        stored_mid = sqlite_mem_db.execute(
            f'SELECT "{debt_col}" FROM "{debt_tbl}" WHERE "{debt_col}" = 333333'
        ).fetchone()[0]
        assert stored_mid == 333333 and type(stored_mid) is int
        sqlite_mem_db.execute(f'UPDATE "{debt_tbl}" SET "{debt_col}" = 0 WHERE "{debt_col}" = 333333')
        stored_zero = sqlite_mem_db.execute(f'SELECT "{debt_col}" FROM "{debt_tbl}" LIMIT 1').fetchone()[0]
    assert stored_zero == 0 and type(stored_zero) is int

    # 1. $100.00 / 3 over 12 consecutive bills -> exact 40000 cents each (zero bias)
    weights = {"alex": 1, "brianna": 1, "chloe": 1}
    debt = {r: Fraction(0) for r in weights}
    totals = {r: 0 for r in weights}
    for _ in range(12):
        shares, debt = e2e.hamilton_split_with_cent_debt(10000, weights, debt)
        assert sum(shares.values()) == 10000
        assert max(shares.values()) - min(shares.values()) == 1
        for r, amt in shares.items():
            totals[r] += amt
    assert totals == {"alex": 40000, "brianna": 40000, "chloe": 40000}
    assert all(d == 0 for d in debt.values())

    # 2. Unequal weights [40, 35, 25] on 10001 cents
    shares_u, _ = e2e.hamilton_split_with_cent_debt(10001, {"a": 40, "b": 35, "c": 25})
    assert sum(shares_u.values()) == 10001

    # 3. Negative solar credit note -10000 / 3
    shares_neg, _ = e2e.hamilton_split_with_cent_debt(-10000, weights)
    assert sum(shares_neg.values()) == -10000

    # 4. Single cent / 4 over 4 bills -> each resident pays 1 cent exactly once
    w4 = {"r1": 1, "r2": 1, "r3": 1, "r4": 1}
    d4 = {r: Fraction(0) for r in w4}
    t4 = {r: 0 for r in w4}
    for _ in range(4):
        s4, d4 = e2e.hamilton_split_with_cent_debt(1, w4, d4)
        assert sum(s4.values()) == 1
        for r, amt in s4.items():
            t4[r] += amt
    assert t4 == {"r1": 1, "r2": 1, "r3": 1, "r4": 1}
    assert all(v == 0 for v in d4.values())


def test_occupancy_day_overlap_proration_and_vacancy_policies(
    docs_dir: Path, sqlite_mem_db: sqlite3.Connection, e2e: Any
) -> None:
    # Bind to docs/06 deliverable (Contract #4 & F18)
    doc6 = docs_dir / "06-financial-ledger-and-splitting-engine.md"
    assert doc6.exists(), f"Missing {doc6}"
    doc6_text = doc6.read_text(encoding="utf-8")
    assert re.search(r"day[- ]by[- ]day|overlap|prorat", doc6_text, re.IGNORECASE), (
        "docs/06 must specify day-by-day occupancy overlap proration"
    )
    missing_pols = [p for p in sorted(e2e.VACANCY_POLICIES) if p not in doc6_text]
    assert not missing_pols, f"docs/06 missing Contract #4 vacancy policies: {missing_pols}"

    # Bind to specs/schema.sql: persist Feb 2028 leap-year occupancy & verify vacancy_policy CHECK if present
    occ_tbl = e2e.find_table(
        sqlite_mem_db,
        ["occupancies", "resident_occupancies", "tenancies", "room_occupancies"],
        [r"occupanc|tenanc"],
    )
    assert occ_tbl is not None, "occupancies table missing in specs/schema.sql"
    occ_overrides: dict[str, Any] = {}
    start_col = e2e.find_column(sqlite_mem_db, occ_tbl, ["start_date", "move_in_date", "from_date"], [r"start.*date|move_in"])
    end_col = e2e.find_column(sqlite_mem_db, occ_tbl, ["end_date", "move_out_date", "to_date"], [r"end.*date|move_out"])
    if start_col:
        occ_overrides[start_col] = "2028-02-01"
    if end_col:
        occ_overrides[end_col] = "2028-02-29"
    e2e.insert_minimal_row(sqlite_mem_db, occ_tbl, overrides=occ_overrides)
    assert sqlite_mem_db.execute(f'SELECT COUNT(*) FROM "{occ_tbl}"').fetchone()[0] >= 1

    for tbl in e2e.list_tables(sqlite_mem_db):
        vp_col = e2e.find_column(sqlite_mem_db, tbl, ["vacancy_policy"], [r"vacancy_policy"])
        if vp_col:
            ddl = e2e.table_ddl(sqlite_mem_db, tbl)
            enum_vals = e2e.extract_check_enum_values(ddl, vp_col)
            if enum_vals:
                assert set(e2e.VACANCY_POLICIES).issubset(set(enum_vals)), (
                    f"{tbl}.{vp_col} CHECK enum missing Contract #4 vacancy policies: {enum_vals}"
                )
                row_count = sqlite_mem_db.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                if row_count >= 1:
                    # Support pre-seeded singleton settings tables (e.g., CHECK (id = 1)) via UPDATE
                    tbl_cols = e2e.table_columns(sqlite_mem_db, tbl)
                    pk_cols = [c["name"] for c in tbl_cols if c["pk"] > 0]
                    if len(pk_cols) == 1:
                        id_col: str | None = pk_cols[0]
                    elif "WITHOUT ROWID" not in ddl.upper():
                        id_col = "rowid"
                    else:
                        id_col = None

                    existing_id = (
                        sqlite_mem_db.execute(f'SELECT "{id_col}" FROM "{tbl}" LIMIT 1').fetchone()[0]
                        if id_col is not None
                        else None
                    )
                    for policy in sorted(e2e.VACANCY_POLICIES):
                        sqlite_mem_db.execute("SAVEPOINT sp_vp_valid")
                        if id_col is not None:
                            sqlite_mem_db.execute(
                                f'UPDATE "{tbl}" SET "{vp_col}" = ? WHERE "{id_col}" = ?',
                                (policy, existing_id),
                            )
                        else:
                            sqlite_mem_db.execute(
                                f'UPDATE "{tbl}" SET "{vp_col}" = ?', (policy,)
                            )
                        sqlite_mem_db.execute("ROLLBACK TO sp_vp_valid")
                        sqlite_mem_db.execute("RELEASE sp_vp_valid")
                    sqlite_mem_db.execute("SAVEPOINT sp_vp_invalid")
                    with pytest.raises(sqlite3.IntegrityError):
                        if id_col is not None:
                            sqlite_mem_db.execute(
                                f'UPDATE "{tbl}" SET "{vp_col}" = ? WHERE "{id_col}" = ?',
                                ("invalid_vacancy_policy", existing_id),
                            )
                        else:
                            sqlite_mem_db.execute(
                                f'UPDATE "{tbl}" SET "{vp_col}" = ?',
                                ("invalid_vacancy_policy",),
                            )
                    sqlite_mem_db.execute("ROLLBACK TO sp_vp_invalid")
                    sqlite_mem_db.execute("RELEASE sp_vp_invalid")
                else:
                    for policy in sorted(e2e.VACANCY_POLICIES):
                        sqlite_mem_db.execute("SAVEPOINT sp_vp_valid")
                        e2e.insert_minimal_row(sqlite_mem_db, tbl, overrides={vp_col: policy})
                        sqlite_mem_db.execute("ROLLBACK TO sp_vp_valid")
                        sqlite_mem_db.execute("RELEASE sp_vp_valid")
                    sqlite_mem_db.execute("SAVEPOINT sp_vp_invalid")
                    with pytest.raises(sqlite3.IntegrityError):
                        e2e.insert_minimal_row(
                            sqlite_mem_db, tbl, overrides={vp_col: "invalid_vacancy_policy"}
                        )
                    sqlite_mem_db.execute("ROLLBACK TO sp_vp_invalid")
                    sqlite_mem_db.execute("RELEASE sp_vp_invalid")

    # Leap year Feb 2028 (29 days inclusive) + mid-month departure + vacancy gap
    start = datetime.date(2028, 2, 1)
    end = datetime.date(2028, 2, 29)
    occupancies = [
        ("alex", datetime.date(2028, 2, 1), datetime.date(2028, 2, 29)),
        ("brianna", datetime.date(2028, 2, 1), datetime.date(2028, 2, 14)),
    ]
    for policy in sorted(e2e.VACANCY_POLICIES):
        res = e2e.prorate_by_occupancy_days(29000, start, end, 2, occupancies, policy)
        assert sum(res.values()) == 29000
        if policy == "absorb_by_active":
            assert "__house_fund__" not in res and "__landlord__" not in res
            assert res["alex"] > res["brianna"]
        elif policy == "charge_house_fund":
            assert res["__house_fund__"] > 0
        elif policy == "charge_landlord":
            assert res["__landlord__"] > 0

    # Temporary over-occupancy overlap (3 active residents in 2 room slots) preserves exact principal
    over_occ = [
        ("alex", datetime.date(2028, 2, 1), datetime.date(2028, 2, 29)),
        ("brianna", datetime.date(2028, 2, 1), datetime.date(2028, 2, 29)),
        ("chloe", datetime.date(2028, 2, 10), datetime.date(2028, 2, 20)),
    ]
    for policy in sorted(e2e.VACANCY_POLICIES):
        over_res = e2e.prorate_by_occupancy_days(29000, start, end, 2, over_occ, policy)
        assert sum(over_res.values()) == 29000

    # 100% vacant period falls back cleanly without division by zero
    vacant_res = e2e.prorate_by_occupancy_days(
        10000, datetime.date(2026, 6, 1), datetime.date(2026, 6, 10), 3, [], "charge_landlord"
    )
    assert vacant_res == {"__landlord__": 10000}


def test_bank_cross_source_dedup_3day_window_and_running_balance(
    docs_dir: Path,
    bank_tx_event_schema: dict[str, Any],
    sqlite_mem_db: sqlite3.Connection,
    e2e: Any,
) -> None:
    # Bind to docs/07 deliverable (Contract #3, F22 & F23)
    doc7 = docs_dir / "07-australian-banking-and-reconciliation.md"
    assert doc7.exists(), f"Missing {doc7}"
    doc7_text = doc7.read_text(encoding="utf-8")
    assert re.search(r"(±\s*3|\+/-\s*3|3[- ]day)", doc7_text, re.IGNORECASE), (
        "docs/07 must document ±3-day cross-source upgrade window"
    )
    assert "unverified_quarantine" in doc7_text, "docs/07 must document unverified_quarantine trust level"
    assert re.search(r"running[-_ ]balance", doc7_text, re.IGNORECASE), (
        "docs/07 must document running-balance same-day deduplication"
    )
    assert "dedup_hash" in doc7_text, "docs/07 must document dedup_hash"

    # Build schema-valid tentative, authoritative, and spoofed events via specs/bank-transaction-event.schema.json
    base_tentative = e2e.make_valid_bank_event_payload(
        bank_tx_event_schema,
        event_id=str(uuid.uuid4()),
        external_tx_id=None,
        dedup_hash=hashlib.sha256(b"westpac-dkim-window-test").hexdigest(),
        source_adapter="email_alert",
        trust_level="verified_dkim_email",
        status="PENDING_TENTATIVE",
        account_id="acct-1",
        direction="credit",
        amount_cents=25000,
        occurred_at="2026-05-10T08:00:00Z",
        settled_at=None,
        osko_reference="ALEX-RENT-W19",
        description="Westpac Fast Transfer ALEX-RENT-W19",
        visibility_scope="PRIVATE_QUARANTINE",
    )
    spoofed = dict(
        base_tentative,
        event_id=str(uuid.uuid4()),
        dedup_hash=hashlib.sha256(b"spoofed-window-test").hexdigest(),
        trust_level="unverified_quarantine",
    )
    auth_base = e2e.make_valid_bank_event_payload(
        bank_tx_event_schema,
        event_id=str(uuid.uuid4()),
        external_tx_id="cdr-auth-01",
        dedup_hash=hashlib.sha256(b"auth-window-test").hexdigest(),
        source_adapter="banksync",
        trust_level="authoritative_api",
        status="SETTLED",
        account_id="acct-1",
        direction="credit",
        amount_cents=25000,
        occurred_at="2026-05-10T08:00:00Z",
        settled_at="2026-05-10T08:00:00Z",
        osko_reference="ALEX-RENT-W19",
        description="Westpac Fast Transfer ALEX-RENT-W19",
        visibility_scope="SHARED_HOUSE",
    )
    for idx, errs in enumerate(
        e2e.validate_json_schema_batch([base_tentative, spoofed, auth_base], bank_tx_event_schema),
        start=1,
    ):
        assert errs == [], f"Bank dedup test payload #{idx} rejected by bank-transaction-event.schema.json: {errs}"

    for delta_days, expected in ((-4, False), (-3, True), (0, True), (3, True), (4, False)):
        auth_dt = datetime.datetime(2026, 5, 10, 8, 0, tzinfo=datetime.timezone.utc) + datetime.timedelta(
            days=delta_days
        )
        auth = {
            **auth_base,
            "occurred_at": auth_dt.isoformat().replace("+00:00", "Z"),
        }
        assert e2e.can_upgrade_tentative_event(base_tentative, auth) is expected

    # Unverified quarantine email MUST NOT auto-upgrade
    assert e2e.can_upgrade_tentative_event(spoofed, auth_base) is False

    # CommBank CSV same-day identical rent payments distinguished by running_balance_cents + persisted in SQLite
    h1 = e2e.compute_bank_dedup_hash("cba-1", "2026-05-01", "credit", 25000, "Fast Transfer Rent", 125000)
    h2 = e2e.compute_bank_dedup_hash("cba-1", "2026-05-01", "credit", 25000, "Fast Transfer Rent", 150000)
    assert h1 != h2 and len(h1) == 64 and len(h2) == 64

    bt_tbl = e2e.find_table(sqlite_mem_db, ["bank_transactions", "bank_transaction_events"], [r"bank_transaction"])
    assert bt_tbl is not None, "bank_transactions table missing in specs/schema.sql"
    dedup_col = e2e.find_column(sqlite_mem_db, bt_tbl, ["dedup_hash"], [r"dedup.*hash"])
    amt_col = e2e.find_column(sqlite_mem_db, bt_tbl, ["amount_cents"], [r"amount_cents"])
    assert dedup_col and amt_col, f"{bt_tbl} missing dedup_hash or amount_cents"

    e2e.insert_minimal_row(sqlite_mem_db, bt_tbl, overrides={dedup_col: h1, amt_col: 25000})
    e2e.insert_minimal_row(sqlite_mem_db, bt_tbl, overrides={dedup_col: h2, amt_col: 25000})
    assert sqlite_mem_db.execute(f'SELECT COUNT(*) FROM "{bt_tbl}"').fetchone()[0] == 2
    with pytest.raises(sqlite3.IntegrityError):
        e2e.insert_minimal_row(sqlite_mem_db, bt_tbl, overrides={dedup_col: h1, amt_col: 25000})


# ---------------------------------------------------------------------------
# Group 2.5 — False-Positive-Safe Zero Placeholder Scan (All 18 Deliverables)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", _REQUIRED_DELIVERABLES)
def test_zero_placeholders_across_all_18_deliverables(
    workspace_root: Path, rel_path: str, e2e: Any
) -> None:
    target = workspace_root / rel_path
    assert target.exists(), f"Missing deliverable: {target}"
    violations = e2e.scan_placeholders(target)
    assert not violations, f"Forbidden placeholder text found in {rel_path}:\n" + "\n".join(violations)


# ---------------------------------------------------------------------------
# Group 2.6 — Prohibited Recommendations & Anti-Pattern Verification
# ---------------------------------------------------------------------------


def test_no_agpl_pymupdf_recommended(docs_dir: Path, all_markdown_paths: list[Path]) -> None:
    doc5 = docs_dir / "05-email-ingestion-and-bill-parsing.md"
    assert doc5.exists(), f"Missing {doc5}"
    doc5_text = doc5.read_text(encoding="utf-8")
    assert "pdfplumber" in doc5_text and "pikepdf" in doc5_text and "pypdfium2" in doc5_text, (
        "docs/05 must select permissive pdfplumber + pikepdf + pypdfium2 stack"
    )

    exclusion_re = re.compile(
        r"\b(exclud\w*|reject\w*|avoid\w*|prohibit\w*|forbid\w*|disqualif\w*|disallow\w*|"
        r"ban(?:ned|s|ning)?|do\s+not\s+use|don't\s+use|not\s+supported|hard\s+no|anti[- ]pattern|"
        r"not\s+(?:use|used|select\w*|recommended|chosen|adopted|included|permitted)|"
        r"never\s+(?:use|used|select\w*|recommend\w*|adopt\w*|choos\w*|include\w*|install\w*|run\w*|bundle\w*|ship\w*|prefer\w*)|"
        r"eliminat\w*|rul(?:e|ed|ing)\s+out|incompatib\w*|non[- ]permissive|cannot\s+use|must\s+not)\b|"
        r"\b(?:violat\w*|conflicts?\s+with|breach\w*|contaminat\w*|infect\w*)\s+[^\n.]{0,50}(?:licens\w*|AGPL|MIT|Apache)\b|"
        r"\b(?:triggers?|causes?|introduces?)\s+(?:an?\s+)?AGPL\b|"
        r"\b(?:instead\s+of|rather\s+than)\s+(?:using\s+)?(?:the\s+)?(?:AGPL(?:[- ]?3\.0)?\s+)?[`*\"']*(?:PyMuPDF|fitz)\b",
        re.IGNORECASE,
    )
    positive_rec_re = re.compile(
        r"\b(?:use|uses|used|using|recommend\w*|select\w*|choos\w*|adopt\w*|prefer\w*|run\w*)\s+"
        r"(?:the\s+)?(?:AGPL(?:[- ]?3\.0)?\s+)?[`*\"']*(?:PyMuPDF|fitz)\b",
        re.IGNORECASE,
    )
    pre_neg_re = re.compile(
        r"\b(?:not|never|don't|do\s+not|cannot|can't|must\s+not|should\s+not|"
        r"avoid\w*|forbid\w*|prohibit\w*|reject\w*|disallow\w*|"
        r"instead\s+of|rather\s+than|without|against|risk\w*|danger\w*|"
        r"ban(?:ned|s|ning)?|exclud\w*|anti[- ]pattern|warning|pitfall|problem\w*|issue\w*|no)\b",
        re.IGNORECASE,
    )
    concessive_third_party_prefix_re = re.compile(
        r"^\s*(?:[-*+]\s+)?(?:while|whereas|although|though)\s+"
        r"(?:other|many|some|most|external|third[- ]party)\b",
        re.IGNORECASE,
    )
    sharehouse_excl_re = re.compile(
        r"\bsharehouse\b[^\n.!?]{0,45}\b(?:excludes?|bans?|rejects?|prohibits?|forbids?|avoids?|does\s+not\s+use|never\s+uses?)\b",
        re.IGNORECASE,
    )
    subord_split_re = re.compile(
        r"(?:[.!?](?:\s+|$)|\b(?:while|whereas|because|since|although|though)\b)",
        re.IGNORECASE,
    )
    copula_split_re = re.compile(r"(?:[,.;!?|]|\b(?:and|but)\b)", re.IGNORECASE)
    post_viol_re = re.compile(
        r"\b(?:violates?|conflicts?\s+with|breaches?|contaminates?|infects?|"
        r"(?:triggers?|causes?|introduces?)\s+(?:an?\s+)?AGPL)\b",
        re.IGNORECASE,
    )
    post_copula_re = re.compile(
        r"^(?:[`*\"')]*(?:\s*\([^)]{0,35}\))?[^,.;!?|]{0,45})?"
        r"\b(?:is|are|was|remains|would\s+be)\s+"
        r"(?:(?:strictly|explicitly|therefore|thus|consequently|permanently|categorically)\s+)*"
        r"(?:excluded|prohibited|forbidden|banned|rejected|disallowed|unsafe|incompatible|non[- ]permissive)\b",
        re.IGNORECASE,
    )
    post_anaphora_re = re.compile(
        r",\s*which\s+(?:violates?|conflicts?\s+with|breaches?|contaminates?|infects?|"
        r"triggers?\s+(?:an?\s+)?AGPL|is\s+[^\n.;]{0,30}(?:excluded|prohibited|forbidden|banned|rejected|incompatible))\b"
        r"|;\s*therefore\s+it\s+is\s+(?:(?:strictly|explicitly)\s+)?(?:excluded|prohibited|forbidden|banned|rejected)\b"
        r"|\band\s+is\s+(?:therefore\s+)?(?:(?:strictly|explicitly)\s+)?(?:excluded|prohibited|forbidden|banned|rejected)\b"
        r"|\|\s*(?:[^\w|\s]{1,6}\s*){0,2}(?:\*\*)?(?:excluded|banned|prohibited|rejected|disqualified|not\s+supported|hard\s+no|anti[- ]pattern|no)\b",
        re.IGNORECASE,
    )

    violations: list[str] = []
    for md_path in all_markdown_paths:
        assert md_path.exists(), f"Missing Markdown deliverable: {md_path}"
        lines = md_path.read_text(encoding="utf-8").splitlines()
        for idx, line in enumerate(lines):
            if re.search(r"\b(PyMuPDF|fitz)\b", line, re.IGNORECASE):
                positive_hit = False
                for pos_m in positive_rec_re.finditer(line):
                    clause_prefix = re.split(r"[.;!?]\s+", line[: pos_m.start()])[-1]
                    prefix_words = re.findall(r"[A-Za-z0-9'-]+", clause_prefix)[-8:]
                    tail = line[pos_m.end() :]
                    same_sentence_suffix = subord_split_re.split(tail, maxsplit=1)[0]
                    same_clause_suffix = same_sentence_suffix.split(";", 1)[0]
                    copula_clause = copula_split_re.split(same_clause_suffix, maxsplit=1)[0]

                    is_concessive_excl = bool(
                        concessive_third_party_prefix_re.match(clause_prefix)
                        and sharehouse_excl_re.search(tail)
                    )
                    if (
                        not pre_neg_re.search(" ".join(prefix_words))
                        and not is_concessive_excl
                        and not post_viol_re.search(same_clause_suffix)
                        and not post_copula_re.search(copula_clause)
                        and not post_anaphora_re.search(same_sentence_suffix)
                    ):
                        violations.append(
                            f"{md_path.name}:{idx + 1} [positive recommendation]: {line.strip()[:140]}"
                        )
                        positive_hit = True
                        break
                if positive_hit:
                    continue
                window = "\n".join(lines[max(0, idx - 2) : min(len(lines), idx + 3)])
                if not exclusion_re.search(window):
                    violations.append(f"{md_path.name}:{idx + 1}: {line.strip()[:140]}")
    assert not violations, (
        "PyMuPDF/fitz mentioned without explicit word-bounded exclusion/negation context (or positively recommended):\n"
        + "\n".join(violations)
    )


def test_screen_scraping_banned_under_asic_epayments_code_12_2(
    docs_dir: Path, e2e: Any
) -> None:
    doc7 = docs_dir / "07-australian-banking-and-reconciliation.md"
    assert doc7.exists(), f"Missing {doc7}"
    text = doc7.read_text(encoding="utf-8")
    assert re.search(r"ePayments\s+Code", text, re.IGNORECASE), (
        "docs/07 must cite ASIC ePayments Code"
    )
    assert re.search(r"12\.2", text), "docs/07 must cite ASIC ePayments Code Clause 12.2"
    assert re.search(r"screen[- ]?scrap", text, re.IGNORECASE), (
        "docs/07 must explicitly address screen-scraping"
    )

    prose = e2e.strip_fenced_code_blocks(text)
    prohibit_kw = (
        r"(?:prohibit\w*|forbid\w*|ban(?:ned|s|ning)?|never|hard\s+no|reject\w*|"
        r"exclud\w*|do\s+not\s+use|don't\s+use|must\s+not)"
    )
    prohibit_before_re = re.compile(
        rf"\b({prohibit_kw})\b[^\n.]{{0,120}}screen[- ]?scrap", re.IGNORECASE
    )
    prohibit_after_re = re.compile(
        rf"screen[- ]?scrap[^\n.]{{0,120}}\b({prohibit_kw})\b", re.IGNORECASE
    )
    neg_of_prohibit_re = re.compile(
        r"\b(?:not|doesn't|does\s+not|do\s+not|don't|never|no\s+longer)\s+$", re.IGNORECASE
    )

    has_explicit_ban = False
    for pat in (prohibit_before_re, prohibit_after_re):
        for m in pat.finditer(prose):
            kw_start = m.start(1)
            line_start = prose.rfind("\n", 0, kw_start) + 1
            before_kw = prose[line_start:kw_start]
            if not neg_of_prohibit_re.search(before_kw):
                has_explicit_ban = True
                break
        if has_explicit_ban:
            break
    assert has_explicit_ban, (
        "docs/07 must explicitly prohibit/ban screen-scraping under ASIC ePayments Code Clause 12.2"
    )

    endorse_scrape_re = re.compile(
        r"\b(?:support\w*|enabl\w*|use|uses|using|recommend\w*|implement\w*|allow\w*)\s+"
        r"(?:optional\s+|legacy\s+|fallback\s+)?[`*\"']*screen[- ]?scrap\w*",
        re.IGNORECASE,
    )
    scrape_pre_neg_re = re.compile(
        r"\b(?:not|never|don't|do\s+not|does\s+not|doesn't|cannot|can't|must\s+not|should\s+not|"
        r"avoid\w*|forbid\w*|prohibit\w*|reject\w*|ban(?:ned|s|ning)?|exclud\w*|"
        r"instead\s+of|rather\s+than|without|against|refus\w*|no|"
        r"risk\w*|danger\w*|warning|pitfall|problem\w*|issue\w*|liability|fraud|breach\w*|violat\w*|"
        r"anti[- ]pattern|third[- ]party|aggregators?|competitors?|"
        r"buxfer|yodlee|basiq|plaid|frollo|akahu|other\s+(?:apps?|tools?|services?))\b",
        re.IGNORECASE,
    )
    subord_split_re = re.compile(
        r"(?:[.!?](?:\s+|$)|\b(?:while|whereas|because|since|although|though)\b)",
        re.IGNORECASE,
    )
    copula_split_re = re.compile(r"(?:[,.;!?|]|\b(?:and|but)\b)", re.IGNORECASE)
    scrape_post_conseq_re = re.compile(
        r"\b(?:voids?|forfeits?|breaches?|violates?|loses?|invalidates?|"
        r"exposes?[^\n.;]{0,40}liabilit\w*|"
        r"requires?\s+sharing\s+[^\n.;]{0,30}password\w*)\b",
        re.IGNORECASE,
    )
    scrape_post_copula_re = re.compile(
        r"^(?:[`*\"')]*(?:\s*\([^)]{0,35}\))?[^,.;!?|]{0,45})?"
        r"\b(?:is|are|was|would\s+be|remains)\s+"
        r"(?:(?:strictly|explicitly|therefore|thus|consequently|permanently|categorically)\s+)*"
        r"(?:excluded|prohibited|forbidden|banned|rejected|disallowed|unsafe|illegal|unacceptable|unsupported)\b",
        re.IGNORECASE,
    )
    scrape_post_anaphora_table_re = re.compile(
        r",\s*which\s+(?:voids?|forfeits?|breaches?|violates?|loses?|invalidates?|"
        r"is\s+[^\n.;]{0,30}(?:excluded|banned|prohibited|forbidden|rejected|unsafe|illegal))\b"
        r"|;\s*therefore\s+it\s+is\s+(?:(?:strictly|explicitly)\s+)?(?:excluded|banned|prohibited|forbidden|rejected)\b"
        r"|\band\s+is\s+(?:therefore\s+)?(?:(?:strictly|explicitly)\s+)?(?:excluded|banned|prohibited|forbidden|rejected)\b"
        r"|\|\s*(?:[^\w|\s]{1,6}\s*){0,2}(?:\*\*)?(?:excluded|banned|prohibited|rejected|disqualified|not\s+supported|hard\s+no|anti[- ]pattern|no)\b",
        re.IGNORECASE,
    )
    scrape_violations: list[str] = []
    for idx, ln in enumerate(prose.splitlines(), start=1):
        for m in endorse_scrape_re.finditer(ln):
            clause_prefix = re.split(r"(?:[.;!?]\s+|\|)", ln[: m.start()])[-1]
            prefix_words = re.findall(r"[A-Za-z0-9'-]+", clause_prefix)[-8:]
            tail = ln[m.end() :]
            same_sentence_suffix = subord_split_re.split(tail, maxsplit=1)[0]
            same_clause_suffix = same_sentence_suffix.split(";", 1)[0]
            copula_clause = copula_split_re.split(same_clause_suffix, maxsplit=1)[0]
            if (
                not scrape_pre_neg_re.search(" ".join(prefix_words))
                and not scrape_post_conseq_re.search(same_clause_suffix)
                and not scrape_post_copula_re.search(copula_clause)
                and not scrape_post_anaphora_table_re.search(same_sentence_suffix)
            ):
                scrape_violations.append(f"docs/07:{idx}: {ln.strip()[:140]}")
                break
    assert not scrape_violations, (
        "docs/07 must not positively endorse screen-scraping:\n" + "\n".join(scrape_violations)
    )


def test_closed_and_non_au_aggregators_excluded_from_spec(
    bank_tx_event_schema: dict[str, Any], docs_dir: Path, e2e: Any
) -> None:
    props = bank_tx_event_schema.get("properties", {})
    adapters = e2e.extract_schema_enum(bank_tx_event_schema, props.get("source_adapter", {})) or set()
    forbidden_present = adapters & set(e2e.PROHIBITED_BANK_ADAPTERS)
    assert not forbidden_present, (
        f"Closed/non-AU/prohibited adapters must not appear in bank-transaction-event.schema.json: {forbidden_present}"
    )

    doc7 = docs_dir / "07-australian-banking-and-reconciliation.md"
    text = doc7.read_text(encoding="utf-8")
    assert re.search(r"GoCardless", text, re.IGNORECASE) and re.search(r"2025", text), (
        "docs/07 must document GoCardless Bank Account Data closure (July 2025)"
    )
    for excluded_name in ("Plaid", "Akahu", "Buxfer"):
        assert re.search(rf"\b{excluded_name}\b", text, re.IGNORECASE), (
            f"docs/07 must document exclusion of {excluded_name}"
        )


def test_transient_rest_states_rejected_in_ha_architecture(
    docs_dir: Path, all_markdown_paths: list[Path]
) -> None:
    doc3 = docs_dir / "03-ha-addon-platform-architecture.md"
    assert doc3.exists(), f"Missing {doc3}"
    doc3_text = doc3.read_text(encoding="utf-8")

    http_write_method_re = re.compile(r"\b(?:POST|PUT|PATCH)\b", re.IGNORECASE)
    get_read_re = re.compile(
        r"""\bGET\b[\s`|(\"']{1,12}(?:https?://[^\s`'\"<>)]+)?(?:/core)?/api/states\b"""
        r"""|(?:/core)?/api/states[^\n]{0,60}\bGET\b"""
        r"""|\.\s*get\s*\([^\n]{0,80}(?:/core)?/api/states\b""",
        re.IGNORECASE,
    )
    curl_read_re = re.compile(r"\bcurl\b[^\n]{0,160}(?:/core)?/api/states\b", re.IGNORECASE)
    curl_write_flag_re = re.compile(
        r"(?:^|\s)(?:-X\s*(?:POST|PUT|PATCH)|--request(?:=|\s+)(?:POST|PUT|PATCH)|-d\b|--data(?:-[a-z]+)?\b)",
        re.IGNORECASE,
    )
    conseq_pred_pat = (
        r"\b(?:does\s+not|doesn't|do\s+not|don't|will\s+not|won't|fail\w*\s+to)\s+persist\b"
        r"|\b(?:disappear\w*|vanish\w*|wiped|cleared|lost)\s+(?:on|across|after)\s+"
        r"(?:a\s+|an?\s+|HA\s+|Home\s+Assistant\s+)?restart\b"
        r"|\blacks?\s+(?:a\s+)?`?unique_id`?\b"
        r"|\bcreates?\s+(?:only\s+)?(?:transient|ephemeral|volatile)\b"
    )
    reject_re = re.compile(
        r"\b(transient|ephemeral|volatile|avoid\w*|reject\w*|never|lost\s+on\s+restart|"
        r"anti[- ]pattern|do\s+not|don't|not\s+persist\w*|forbid\w*|prohibit\w*|why\s+not|"
        r"deprecated|non[- ]persistent|ban(?:ned|s|ning)?|disallowed?|must\s+not|"
        r"exclud\w*|disqualif\w*|not\s+supported|hard\s+no)\b|"
        r"\b(?:instead\s+of|rather\s+than)\s+[^\n]{0,40}(?:/core)?/api/states\b|"
        + conseq_pred_pat,
        re.IGNORECASE,
    )
    positive_states_re = re.compile(
        r"""\b(?:use|uses|using|publish\w*|push\w*|post(?:ing|s)?\s+to|write|writes|writing|create|creates|creating|recommend\w*)\b"""
        r"""((?:(?!\.\s)[^\n;!?|]){0,50}?)(?:POST\s+)?[`*\"']*(?:https?://[^\s`'\"<>)]+)?(?:/core)?/api/states\b""",
        re.IGNORECASE,
    )
    states_pre_neg_re = re.compile(
        r"\b(?:not|never|don't|do\s+not|cannot|can't|must\s+not|should\s+not|"
        r"avoid\w*|forbid\w*|prohibit\w*|reject\w*|instead\s+of|rather\s+than|"
        r"without|against|risk\w*|danger\w*|ban(?:ned|s|ning)?|exclud\w*|"
        r"anti[- ]pattern|warning|pitfall|why\s+not|no)\b",
        re.IGNORECASE,
    )
    subord_split_re = re.compile(
        r"(?:[.!?](?:\s+|$)|\b(?:while|whereas|because|since|although|though)\b)",
        re.IGNORECASE,
    )
    copula_split_re = re.compile(r"(?:[,.;!?|]|\b(?:and|but)\b)", re.IGNORECASE)
    states_post_conseq_re = re.compile(conseq_pred_pat, re.IGNORECASE)
    states_post_copula_re = re.compile(
        r"^(?:[`*\"'/*)]*(?:\s*\([^)]{0,35}\))?[^,.;!?|]{0,45})?"
        r"\b(?:is|are|was|remains|would\s+be)\s+"
        r"(?:(?:strictly|explicitly|therefore|thus|consequently)\s+)*"
        r"(?:excluded|prohibited|forbidden|banned|rejected|disallowed|unsafe|transient|"
        r"ephemeral|volatile|non[- ]persistent|not\s+persistent|lost\s+on\s+restart|an?\s+anti[- ]pattern)\b",
        re.IGNORECASE,
    )
    states_post_anaphora_table_re = re.compile(
        r",\s*which\s+(?:does\s+not\s+persist|disappear\w*|lacks?\s+(?:a\s+)?`?unique_id`?|"
        r"is\s+[^\n.;]{0,30}(?:excluded|banned|prohibited|transient|ephemeral|volatile|an?\s+anti[- ]pattern))\b"
        r"|;\s*therefore\s+it\s+is\s+(?:(?:strictly|explicitly)\s+)?(?:excluded|banned|prohibited|rejected)\b"
        r"|\band\s+is\s+(?:therefore\s+)?(?:(?:strictly|explicitly)\s+)?(?:excluded|banned|prohibited|rejected)\b"
        r"|\|\s*(?:[^\w|\s]{1,6}\s*){0,2}(?:\*\*)?(?:excluded|banned|prohibited|rejected|disqualified|not\s+supported|hard\s+no|anti[- ]pattern|no)\b",
        re.IGNORECASE,
    )

    doc3_states_hits = 0
    violations: list[str] = []
    for md_path in all_markdown_paths:
        assert md_path.exists(), f"Missing Markdown deliverable: {md_path}"
        lines = md_path.read_text(encoding="utf-8").splitlines()
        is_doc3 = md_path.name == "03-ha-addon-platform-architecture.md"
        for idx, ln in enumerate(lines):
            if not re.search(r"/core/api/states|/api/states", ln):
                continue
            has_write_to_states = any(
                not re.search(r"\bGET\b", (m.group(1) or ""), re.IGNORECASE)
                for m in positive_states_re.finditer(ln)
            )
            if (
                not http_write_method_re.search(ln)
                and not (curl_read_re.search(ln) and curl_write_flag_re.search(ln))
                and not has_write_to_states
                and (
                    get_read_re.search(ln)
                    or (curl_read_re.search(ln) and not curl_write_flag_re.search(ln))
                )
            ):
                continue
            if is_doc3:
                doc3_states_hits += 1

            positive_hit = False
            for pos_m in positive_states_re.finditer(ln):
                between_text = pos_m.group(1) or ""
                if re.search(r"\bGET\b", between_text, re.IGNORECASE):
                    continue
                clause_prefix = re.split(r"[.;!?]\s+", ln[: pos_m.start()])[-1]
                prefix_words = re.findall(r"[A-Za-z0-9'-]+", clause_prefix)[-8:]
                tail = ln[pos_m.end() :]
                same_sentence_suffix = subord_split_re.split(tail, maxsplit=1)[0]
                same_clause_suffix = same_sentence_suffix.split(";", 1)[0]
                copula_clause = copula_split_re.split(same_clause_suffix, maxsplit=1)[0]
                if (
                    not states_pre_neg_re.search(" ".join(prefix_words))
                    and not states_pre_neg_re.search(between_text)
                    and not states_post_conseq_re.search(same_clause_suffix)
                    and not states_post_copula_re.search(copula_clause)
                    and not states_post_anaphora_table_re.search(same_sentence_suffix)
                ):
                    violations.append(
                        f"{md_path.name}:{idx + 1} [endorses POST /api/states]: {ln.strip()[:140]}"
                    )
                    positive_hit = True
                    break
            if positive_hit:
                continue

            window = "\n".join(lines[max(0, idx - 3) : min(len(lines), idx + 4)])
            if not reject_re.search(window):
                violations.append(
                    f"{md_path.name}:{idx + 1} [missing ±3-line rejection/anti-pattern warning]: {ln.strip()[:140]}"
                )

    assert doc3_states_hits >= 1, (
        "docs/03 must discuss and reject transient POST /core/api/states anti-pattern"
    )
    assert not violations, (
        "Transient POST /core/api/states referenced without rejection warning (or positively endorsed):\n"
        + "\n".join(violations)
    )
    assert re.search(r"MQTT\s+Discovery", doc3_text, re.IGNORECASE) and re.search(
        r"HACS", doc3_text
    ), "docs/03 must select phased MQTT Discovery + optional HACS Companion Integration"
