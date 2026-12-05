"""Unit & integration tests for ShareHouse ledger, Hamilton rounding, proration, FX & simplification."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import UTC, date, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry, discover_and_register_services
from sharehouse.db.engine import DatabaseManager, begin_immediate
from sharehouse.ledger.coa import (
    BILL_CATEGORY_TO_EXPENSE_CODE,
    CANONICAL_COA_ACCOUNTS,
    expense_account_for_category,
)
from sharehouse.ledger.debt_simplifier import (
    compute_operational_balances_for_simplification,
    simplify_debts,
)
from sharehouse.ledger.fx import compute_fx_clearing_delta, convert_to_base_cents
from sharehouse.ledger.hamilton import MICRO_SCALE, hamilton_allocate
from sharehouse.ledger.proration import OccupancySpec, RoomSpec, compute_day_by_day_proration
from sharehouse.ledger.service import LedgerService
from sharehouse.ledger.splitting import (
    SplitValidationError,
    advance_recurring_date,
    compute_bill_split,
)
from sharehouse.security.audit import AuditLogger
from sharehouse.security.vault import SecretVault


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_registry(tmp_path: Path) -> tuple[ServiceRegistry, sqlite3.Connection]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    opts = RuntimeOptions(
        data_dir=data_dir,
        database_url=f"sqlite:///{data_dir / 'sharehouse.db'}",
        vault_db_path=data_dir / "vault.db",
        master_key_path=data_dir / ".master.key",
    )
    db = DatabaseManager(opts.resolved_database_url)
    db.bootstrap_schema()
    vault = SecretVault(opts.resolved_vault_db_path, opts.resolved_master_key_path)
    vault.initialize()
    audit = AuditLogger(vault)
    reg = ServiceRegistry(options=opts, db=db, vault=vault, audit=audit)
    registered = discover_and_register_services(reg, opts)
    assert "sharehouse.ledger" in registered
    conn = db.open_raw_connection()
    now = _now_iso()
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO house_settings (
                house_id, house_name, default_currency, timezone, vacancy_policy, created_at, updated_at
            ) VALUES ('default', 'Test ShareHouse', 'AUD', 'Australia/Sydney', 'absorb_by_active', ?, ?);
            """,
            (now, now),
        )
    return reg, conn


def _seed_house_residents_and_rooms(conn: sqlite3.Connection) -> None:
    now = _now_iso()
    with begin_immediate(conn):
        for rid, name, weight in (("r1", "Room 1", 1000), ("r2", "Room 2", 1000)):
            conn.execute(
                """
                INSERT INTO rooms (id, house_id, name, weight_milli, is_active, created_at, updated_at)
                VALUES (?, 'default', ?, ?, 1, ?, ?);
                """,
                (rid, name, weight, now, now),
            )
        for res_id, name, role in (
            ("alice", "Alice", "admin"),
            ("bob", "Bob", "member"),
            ("carol", "Carol", "member"),
        ):
            conn.execute(
                """
                INSERT INTO residents (
                    id, house_id, ha_user_id, display_name, full_name, role, is_active, created_at, updated_at
                ) VALUES (?, 'default', ?, ?, ?, ?, 1, ?, ?);
                """,
                (res_id, f"ha-{res_id}", name, f"{name} Test", role, now, now),
            )
        conn.execute(
            """
            INSERT INTO occupancies (id, house_id, resident_id, room_id, move_in_date, created_at, updated_at)
            VALUES ('occ1', 'default', 'alice', 'r1', '2025-01-01', ?, ?),
                   ('occ2', 'default', 'bob', 'r2', '2025-01-01', ?, ?),
                   ('occ3', 'default', 'carol', 'r2', '2025-01-01', ?, ?);
            """,
            (now, now, now, now, now, now),
        )


def _insert_bill(
    conn: sqlite3.Connection,
    *,
    bill_id: str | None = None,
    vendor_id: str | None = None,
    vendor_name: str = "Origin Energy",
    category: str = "electricity",
    currency: str = "AUD",
    base_currency: str = "AUD",
    fx_numerator: int = 1,
    fx_denominator: int = 1,
    fx_fee_cents: int = 0,
    issue_date: str = "2026-01-31",
    due_date: str | None = "2026-02-14",
    period_start: str | None = "2026-01-01",
    period_end: str | None = "2026-01-31",
    new_charges_cents: int = 10000,
    previous_balance_cents: int = 0,
    payments_received_cents: int = 0,
    adjustments_credits_cents: int = 0,
    personal_excluded_cents: int = 0,
    payment_method: str = "manual",
    paid_by_resident_id: str | None = None,
    split_strategy: str = "equal",
    vacancy_policy: str = "absorb_by_active",
    usage_quantity: float | None = None,
    usage_unit: str | None = None,
) -> str:
    bid = bill_id or f"bill_{uuid.uuid4().hex[:12]}"
    now = _now_iso()
    total_due = (
        previous_balance_cents
        - payments_received_cents
        + new_charges_cents
        + adjustments_credits_cents
    )
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_id, vendor_name, category, currency, base_currency,
                fx_numerator, fx_denominator, fx_fee_cents, issue_date, due_date,
                period_start, period_end, new_charges_cents, previous_balance_cents,
                payments_received_cents, adjustments_credits_cents, personal_excluded_cents,
                tax_cents, total_amount_due_cents, is_credit_note, meter_read_type,
                payment_method, paid_by_resident_id, extraction_tier, confidence_score,
                validation_status, status, split_strategy, vacancy_policy_applied,
                usage_quantity, usage_unit, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'actual', ?, ?, 'manual', 1.0, 'PASS', 'NEEDS_REVIEW', ?, ?, ?, ?, ?, ?);
            """,
            (
                bid,
                vendor_id,
                vendor_name,
                category,
                currency,
                base_currency,
                fx_numerator,
                fx_denominator,
                fx_fee_cents,
                issue_date,
                due_date,
                period_start,
                period_end,
                new_charges_cents,
                previous_balance_cents,
                payments_received_cents,
                adjustments_credits_cents,
                personal_excluded_cents,
                total_due,
                1 if new_charges_cents + adjustments_credits_cents < 0 else 0,
                payment_method,
                paid_by_resident_id,
                split_strategy,
                vacancy_policy,
                usage_quantity,
                usage_unit,
                now,
                now,
            ),
        )
    return bid


def test_coa_28_accounts_and_category_mapping(tmp_path: Path) -> None:
    reg, conn = _make_registry(tmp_path)
    try:
        db_codes = {str(r["code"]) for r in conn.execute("SELECT code FROM accounts;").fetchall()}
        assert len(CANONICAL_COA_ACCOUNTS) == 28
        assert {a.code for a in CANONICAL_COA_ACCOUNTS} == db_codes
        assert len(BILL_CATEGORY_TO_EXPENSE_CODE) == 10
        assert expense_account_for_category("electricity") == "5010"
        assert expense_account_for_category("water") == "5030"
        assert expense_account_for_category("other") == "5190"
    finally:
        conn.close()
        reg.db.close()


def test_hamilton_12_month_zero_bias_and_credit_note() -> None:
    debts = {"alice": 0, "bob": 0, "carol": 0}
    totals = {"alice": 0, "bob": 0, "carol": 0}
    weights = {"alice": 1, "bob": 1, "carol": 1}

    expected_winners = ["alice", "bob", "carol"] * 4
    for m_idx, expected_winner in enumerate(expected_winners):
        shares, deltas = hamilton_allocate(10000, weights, debts)
        assert sum(shares.values()) == 10000
        assert shares[expected_winner] == 3334
        for r in ("alice", "bob", "carol"):
            totals[r] += shares[r]
            debts[r] += deltas[r]
        if (m_idx + 1) % 3 == 0:
            assert debts == {"alice": 0, "bob": 0, "carol": 0}

    assert totals == {"alice": 40000, "bob": 40000, "carol": 40000}

    # Negative credit note (-10000) when alice has highest debt (+666,666) gives alice -3334
    neg_shares, _ = hamilton_allocate(
        -10000,
        weights,
        {"alice": 666_666, "bob": -333_333, "carol": -333_333},
    )
    assert sum(neg_shares.values()) == -10000
    assert neg_shares == {"alice": -3334, "bob": -3333, "carol": -3333}
    assert MICRO_SCALE == 1_000_000


def test_day_by_day_proration_all_3_policies_and_vacancy_guards() -> None:
    rooms = [RoomSpec("r1", 1000), RoomSpec("r2", 1000)]
    occs = [
        OccupancySpec("alice", "r1", date(2026, 1, 1), date(2026, 2, 15)),
        OccupancySpec("dave", "r1", date(2026, 3, 1), date(2026, 3, 31)),
        OccupancySpec("bob", "r2", date(2026, 1, 1), date(2026, 3, 31)),
    ]

    # Part A: $180.00 (18000c) across all 3 policies
    p_absorb = compute_day_by_day_proration(
        period_start="2026-01-01",
        period_end="2026-03-31",
        rooms=rooms,
        occupancies=occs,
        vacancy_policy="absorb_by_active",
    )
    assert p_absorb.total_period_days == 90
    assert p_absorb.resident_fractions["alice"] == Fraction(46, 180)
    assert p_absorb.resident_fractions["bob"] == Fraction(103, 180)
    assert p_absorb.resident_fractions["dave"] == Fraction(31, 180)

    p_fund = compute_day_by_day_proration(
        period_start="2026-01-01",
        period_end="2026-03-31",
        rooms=rooms,
        occupancies=occs,
        vacancy_policy="charge_house_fund",
    )
    assert p_fund.resident_fractions["alice"] == Fraction(46, 180)
    assert p_fund.resident_fractions["bob"] == Fraction(90, 180)
    assert p_fund.resident_fractions["dave"] == Fraction(31, 180)
    assert p_fund.house_fund_fraction == Fraction(13, 180)

    p_landlord = compute_day_by_day_proration(
        period_start="2026-01-01",
        period_end="2026-03-31",
        rooms=rooms,
        occupancies=occs,
        vacancy_policy="charge_landlord",
    )
    assert p_landlord.landlord_fraction == Fraction(13, 180)

    # Couples sharing Room 1 must NOT mask vacant Room 2
    couple_occs = [
        OccupancySpec("alice", "r1", date(2026, 1, 1), date(2026, 1, 10)),
        OccupancySpec("carol", "r1", date(2026, 1, 1), date(2026, 1, 10)),
    ]
    p_couple = compute_day_by_day_proration(
        period_start="2026-01-01",
        period_end="2026-01-10",
        rooms=rooms,
        occupancies=couple_occs,
        vacancy_policy="charge_house_fund",
    )
    assert p_couple.resident_fractions["alice"] == Fraction(1, 4)
    assert p_couple.resident_fractions["carol"] == Fraction(1, 4)
    assert p_couple.house_fund_fraction == Fraction(1, 2)

    # Partial full-house vacancy gap under absorb_by_active -> rescales + FULL_HOUSE_VACANCY_GAP
    gap_occs = [OccupancySpec("alice", "r1", date(2026, 1, 1), date(2026, 1, 5))]
    p_gap = compute_day_by_day_proration(
        period_start="2026-01-01",
        period_end="2026-01-10",
        rooms=rooms,
        occupancies=gap_occs,
        vacancy_policy="absorb_by_active",
    )
    assert "FULL_HOUSE_VACANCY_GAP" in p_gap.flags
    assert p_gap.resident_fractions["alice"] == Fraction(1)

    # 100% period vacancy -> no ZeroDivisionError + TOTAL_PERIOD_VACANCY_NO_OCCUPANTS
    p_empty = compute_day_by_day_proration(
        period_start="2026-01-01",
        period_end="2026-01-10",
        rooms=rooms,
        occupancies=[],
        vacancy_policy="absorb_by_active",
        total_vacancy_fallback="charge_landlord",
    )
    assert "TOTAL_PERIOD_VACANCY_NO_OCCUPANTS" in p_empty.flags
    assert p_empty.landlord_fraction == Fraction(1)


def test_all_7_split_strategies_and_fx(tmp_path: Path) -> None:
    reg, conn = _make_registry(tmp_path)
    try:
        _seed_house_residents_and_rooms(conn)
        now = _now_iso()
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO resident_privacy_settings (
                    resident_id, presence_away_opt_in, submeter_attribution_opt_in,
                    updated_by_resident_id, updated_at
                ) VALUES ('bob', 0, 1, 'bob', ?);
                """,
                (now,),
            )

        # 1. equal & 2. room_weight
        b1 = _insert_bill(
            conn, new_charges_cents=19460, period_start="2026-01-01", period_end="2026-01-31"
        )
        s_eq = compute_bill_split(
            conn, bill_id=b1, split_strategy="equal", vacancy_policy="absorb_by_active"
        )
        assert sum(s.share_cents for s in s_eq.shares) == 19460

        s_rw = compute_bill_split(
            conn, bill_id=b1, split_strategy="room_weight", vacancy_policy="absorb_by_active"
        )
        by_res_rw = {s.resident_id: s.share_cents for s in s_rw.shares}
        # Room 1 (alice) = 1000, Room 2 (bob+carol) = 500 each -> 50% / 25% / 25%
        assert by_res_rw == {"alice": 9730, "bob": 4865, "carol": 4865}

        # 3. fixed_plus_remainder
        s_fix = compute_bill_split(
            conn,
            bill_id=b1,
            split_strategy="fixed_plus_remainder",
            vacancy_policy="absorb_by_active",
            fixed_cents_by_resident={"alice": 1460},
        )
        assert {s.resident_id: s.share_cents for s in s_fix.shares} == {
            "alice": 7460,
            "bob": 6000,
            "carol": 6000,
        }

        # 4. percentage_bps
        with pytest.raises(SplitValidationError):
            compute_bill_split(
                conn,
                bill_id=b1,
                split_strategy="percentage_bps",
                vacancy_policy="absorb_by_active",
                bps_by_resident={"alice": 5000, "bob": 4000, "carol": 999},
            )
        s_bps = compute_bill_split(
            conn,
            bill_id=b1,
            split_strategy="percentage_bps",
            vacancy_policy="absorb_by_active",
            bps_by_resident={"alice": 5000, "bob": 3000, "carol": 2000},
        )
        assert {s.resident_id: s.share_cents for s in s_bps.shares} == {
            "alice": 9730,
            "bob": 5838,
            "carol": 3892,
        }

        # 5. hybrid_supply_plus_usage (with Alice away for entire period -> supply split 3-way, usage split Bob+Carol)
        with begin_immediate(conn):
            conn.execute(
                "UPDATE residents SET away_mode_active = 1, away_from = '2026-01-01', away_until = '2026-01-31' WHERE id = 'alice';"
            )
        b_hyb = _insert_bill(
            conn, new_charges_cents=15000, period_start="2026-01-01", period_end="2026-01-31"
        )
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO bill_line_items (bill_id, line_order, description, charge_type, amount_cents, allocation_mode)
                VALUES (?, 0, 'Daily Supply', 'supply_charge', 3000, 'house_split'),
                       (?, 1, 'Usage kWh', 'usage_charge', 12000, 'house_split');
                """,
                (b_hyb, b_hyb),
            )
        s_hyb = compute_bill_split(
            conn,
            bill_id=b_hyb,
            split_strategy="hybrid_supply_plus_usage",
            vacancy_policy="absorb_by_active",
        )
        by_res_hyb = {s.resident_id: s.share_cents for s in s_hyb.shares}
        assert by_res_hyb == {"alice": 1000, "bob": 7000, "carol": 7000}

        with begin_immediate(conn):
            conn.execute(
                "UPDATE residents SET away_mode_active = 0, away_from = NULL, away_until = NULL WHERE id = 'alice';"
            )

        # 6. ha_submeter_kwh + guardrails
        b_sub = _insert_bill(
            conn,
            new_charges_cents=10000,
            usage_quantity=100.0,
            usage_unit="kWh",
            period_start="2026-01-01",
            period_end="2026-01-31",
        )
        s_sub = compute_bill_split(
            conn,
            bill_id=b_sub,
            split_strategy="ha_submeter_kwh",
            vacancy_policy="absorb_by_active",
            submeter_wh_by_resident={"bob": 40_000},
        )
        # Bob gets 40% direct (4000c) + 1/3 of remaining 60% (2000c) = 6000c; Alice & Carol get 2000c each
        assert {s.resident_id: s.share_cents for s in s_sub.shares} == {
            "alice": 2000,
            "bob": 6000,
            "carol": 2000,
        }
        s_sub_over = compute_bill_split(
            conn,
            bill_id=b_sub,
            split_strategy="ha_submeter_kwh",
            vacancy_policy="absorb_by_active",
            submeter_wh_by_resident={"bob": 120_000},
        )
        assert "SUBMETER_EXCEEDS_BILL" in s_sub_over.flags

        # 7. itemized_lines with personal_excluded & subset_split
        b_item = _insert_bill(
            conn, new_charges_cents=10000, period_start="2026-01-01", period_end="2026-01-31"
        )
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO bill_line_items (bill_id, line_order, description, charge_type, amount_cents, allocation_mode, assigned_resident_ids_json)
                VALUES (?, 0, 'Detergent', 'other', 3000, 'house_split', '[]'),
                       (?, 1, 'Coffee Beans', 'other', 4500, 'subset_split', '["alice","bob"]'),
                       (?, 2, 'Alex Shampoo', 'other', 2500, 'personal_excluded', '[]');
                """,
                (b_item, b_item, b_item),
            )
        s_item = compute_bill_split(
            conn,
            bill_id=b_item,
            split_strategy="itemized_lines",
            vacancy_policy="absorb_by_active",
        )
        assert s_item.personal_excluded_cents == 2500
        assert s_item.splittable_principal_cents == 7500
        assert sum(s.share_cents for s in s_item.shares) == 7500
        assert {s.resident_id: s.share_cents for s in s_item.shares} == {
            "alice": 3250,
            "bob": 3250,
            "carol": 1000,
        }

        # FX integer conversion & clearing delta
        assert (
            convert_to_base_cents(1000, fx_numerator=153, fx_denominator=100, fx_fee_cents=50)
            == 1580
        )
        assert compute_fx_clearing_delta(1585, 1580) == 5

        # Recurring date clamp Jan 31 -> Feb 28
        assert advance_recurring_date("2026-01-31", "monthly") == date(2026, 2, 28)
    finally:
        conn.close()
        reg.db.close()


def test_ledger_service_double_entry_arrears_reversals_and_immutability(tmp_path: Path) -> None:
    reg, conn = _make_registry(tmp_path)
    events: list[tuple[str, dict[str, Any]]] = []

    class DummyBus:
        async def emit_ha_event(self, event_type: str, payload: dict[str, Any]) -> None:
            events.append((event_type, payload))

        async def publish_mqtt_state(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def enqueue_actionable_notification(self, *args: Any, **kwargs: Any) -> str | None:
            return None

    reg.event_bus = DummyBus()
    ledger = reg.ledger
    assert isinstance(ledger, LedgerService)

    try:
        _seed_house_residents_and_rooms(conn)
        now = _now_iso()
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO vendor_profiles (id, house_id, vendor_slug, vendor_name, category, created_at, updated_at)
                VALUES ('v_origin', 'default', 'origin-energy', 'Origin Energy', 'electricity', ?, ?);
                """,
                (now, now),
            )

        # Month 1: $180.00 -> $60.00 each
        b1 = _insert_bill(conn, vendor_id="v_origin", new_charges_cents=18000)
        e1 = ledger.post_bill_approval(conn, b1, "ha-alice", "ingress")
        assert e1
        assert ledger.get_resident_balances(conn) == {"alice": 6000, "bob": 6000, "carol": 6000}

        # Alice & Bob pay $60.00 each; Carol owes $60.00
        ledger.post_payment_inflow(
            conn,
            resident_id="alice",
            amount_cents=6000,
            currency="AUD",
            effective_date="2026-02-05",
            actor_user_id="ha-alice",
            auth_channel="ingress",
            bill_id=b1,
        )
        ledger.post_payment_inflow(
            conn,
            resident_id="bob",
            amount_cents=6000,
            currency="AUD",
            effective_date="2026-02-05",
            actor_user_id="ha-alice",
            auth_channel="ingress",
            bill_id=b1,
        )

        # Month 2: $180.00 carried over + $240.00 new = $420.00 total_due -> MUST split $240.00 only!
        b2 = _insert_bill(
            conn,
            vendor_id="v_origin",
            previous_balance_cents=18000,
            payments_received_cents=0,
            new_charges_cents=24000,
            issue_date="2026-02-28",
            due_date="2026-03-14",
            period_start="2026-02-01",
            period_end="2026-02-28",
        )
        ledger.post_bill_approval(conn, b2, "ha-alice", "ingress")
        assert ledger.get_resident_balances(conn) == {
            "alice": 8000,
            "bob": 8000,
            "carol": 14000,
        }

        # Verify SQLite immutability triggers block UPDATE/DELETE on journal_entries & ledger_lines
        with pytest.raises(sqlite3.DatabaseError, match="IMMUTABLE_JOURNAL_ENTRY"):
            conn.execute("UPDATE journal_entries SET memo = 'tamper' WHERE id = ?;", (e1,))
        with pytest.raises(sqlite3.DatabaseError, match="IMMUTABLE_LEDGER_LINE"):
            conn.execute("DELETE FROM ledger_lines WHERE journal_entry_id = ?;", (e1,))

        # Verify reversal + replacement atomically updates bill & restores balances
        b2_amend = _insert_bill(
            conn,
            vendor_id="v_origin",
            previous_balance_cents=18000,
            payments_received_cents=0,
            new_charges_cents=21000,
            issue_date="2026-03-01",
            due_date="2026-03-14",
            period_start="2026-02-01",
            period_end="2026-02-28",
        )
        rev_id, new_id = ledger.reverse_and_replace_bill(conn, b2, b2_amend, "ha-alice", "ingress")
        assert rev_id and new_id
        b2_status = conn.execute("SELECT status FROM bills WHERE id = ?;", (b2,)).fetchone()
        assert b2_status is not None and b2_status["status"] == "VOIDED_AMENDED"
        assert ledger.get_resident_balances(conn) == {
            "alice": 7000,
            "bob": 7000,
            "carol": 13000,
        }

        # $0.00 bill -> PAID_ZERO without empty journal entry
        b_zero = _insert_bill(conn, vendor_id="v_origin", new_charges_cents=0)
        e_zero = ledger.post_bill_approval(conn, b_zero, "ha-alice", "ingress")
        assert e_zero == ""
        assert (
            conn.execute("SELECT status FROM bills WHERE id = ?;", (b_zero,)).fetchone()["status"]
            == "PAID_ZERO"
        )

        # Negative solar credit note -> CREDIT_NOTE (4010)
        b_cred = _insert_bill(
            conn, vendor_id="v_origin", new_charges_cents=13200, adjustments_credits_cents=-17720
        )
        e_cred = ledger.post_bill_approval(conn, b_cred, "ha-alice", "ingress")
        assert (
            conn.execute(
                "SELECT entry_type FROM journal_entries WHERE id = ?;", (e_cred,)
            ).fetchone()["entry_type"]
            == "CREDIT_NOTE"
        )

        # Verify global accounting conservation: SUM(5xxx) - (SUM(4010) + SUM(4900)) == 0
        inv = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN ll.account_code LIKE '5%' THEN ll.debit_cents - ll.credit_cents ELSE 0 END), 0) AS exp,
                COALESCE(SUM(CASE WHEN ll.account_code IN ('4010', '4900') THEN ll.credit_cents - ll.debit_cents ELSE 0 END), 0) AS rec
            FROM ledger_lines ll
            JOIN journal_entries je ON je.id = ll.journal_entry_id
            WHERE je.is_posted = 1;
            """
        ).fetchone()
        assert int(inv["exp"]) == int(inv["rec"])
    finally:
        conn.close()
        reg.db.close()


def test_debt_simplification_house_pool_greedy_and_exact_dp(tmp_path: Path) -> None:
    # Worked 4-resident proof from docs/06 §8.3:
    # Alice -3000, Bob +2500, Carol -5000, Dave +5500 -> 3 transfers totaling 8000c
    bals = {"alice": -3000, "bob": 2500, "carol": -5000, "dave": 5500}
    p2p = simplify_debts(bals, mode="peer_to_peer", algorithm="greedy_max_heap")
    assert len(p2p) == 3
    assert sum(t.amount_cents for t in p2p) == 8000
    assert [(t.from_resident_id, t.to_target_id, t.amount_cents) for t in p2p] == [
        ("dave", "carol", 5000),
        ("bob", "alice", 2500),
        ("dave", "alice", 500),
    ]

    # Exact DP finds 2 disjoint zero-sum pairs -> 2 transfers instead of 3 on tricky case
    tricky = {"a": 1000, "b": -1000, "c": 700, "d": -300, "e": -400}
    dp_res = simplify_debts(tricky, mode="peer_to_peer", algorithm="exact_dp")
    assert len(dp_res) == 3  # {a,b} -> 1, {c,d,e} -> 2

    # House pool mode
    pool_res = simplify_debts(bals, mode="house_pool")
    assert [(t.from_resident_id, t.to_target_type, t.amount_cents) for t in pool_res] == [
        ("bob", "HOUSE_POOL", 2500),
        ("dave", "HOUSE_POOL", 5500),
    ]

    # Verify DISPUTED shares are excluded from operational balances for simplification
    reg, conn = _make_registry(tmp_path)
    try:
        _seed_house_residents_and_rooms(conn)
        ledger = reg.ledger
        assert isinstance(ledger, LedgerService)
        b1 = _insert_bill(conn, new_charges_cents=9000)
        ledger.post_bill_approval(conn, b1, "ha-alice", "ingress")
        with begin_immediate(conn):
            conn.execute("UPDATE bills SET status = 'DISPUTED' WHERE id = ?;", (b1,))
            conn.execute("UPDATE bill_splits SET status = 'DISPUTED' WHERE bill_id = ?;", (b1,))
        op_bals = compute_operational_balances_for_simplification(conn)
        assert op_bals == {"alice": 0, "bob": 0, "carol": 0}
    finally:
        conn.close()
        reg.db.close()


def test_regression_zero_cent_debt_conservation_and_reversals(tmp_path: Path) -> None:
    """Zero-cent shares must still persist cent_debt_delta_micro_units so SUM == 0 holds."""
    reg, conn = _make_registry(tmp_path)
    ledger = reg.ledger
    assert isinstance(ledger, LedgerService)
    try:
        _seed_house_residents_and_rooms(conn)
        b_1c = _insert_bill(conn, new_charges_cents=1)
        e_1c = ledger.post_bill_approval(conn, b_1c, "ha-alice", "ingress")
        assert e_1c

        rows = conn.execute(
            "SELECT resident_id, cent_debt_micro_units FROM resident_cent_debts WHERE house_id = 'default' ORDER BY resident_id ASC;"
        ).fetchall()
        debts = {str(r["resident_id"]): int(r["cent_debt_micro_units"]) for r in rows}
        assert len(debts) == 3
        assert sum(debts.values()) == 0
        assert debts == {"alice": 666_666, "bob": -333_333, "carol": -333_333}

        # Reversing the 1-cent bill must also reverse the 0-cent residents' deltas
        ledger.reverse_entry(
            conn, entry_id=e_1c, actor_user_id="ha-alice", auth_channel="ingress", memo="Undo 1c"
        )
        rows_after_rev = conn.execute(
            "SELECT resident_id, cent_debt_micro_units FROM resident_cent_debts WHERE house_id = 'default';"
        ).fetchall()
        assert sum(int(r["cent_debt_micro_units"]) for r in rows_after_rev) == 0

        # Consumable purchase of 1 cent split 3 ways also preserves SUM(cent_debt_micro_units) == 0
        ledger.post_consumable_purchase(
            conn,
            consumable_id="cons_1",
            bought_by_resident_id="alice",
            amount_cents=1,
            currency="AUD",
            funding_source="equal_split",
            effective_date="2026-02-01",
            actor_user_id="ha-alice",
            auth_channel="ingress",
        )
        rows_cons = conn.execute(
            "SELECT resident_id, cent_debt_micro_units FROM resident_cent_debts WHERE house_id = 'default';"
        ).fetchall()
        assert sum(int(r["cent_debt_micro_units"]) for r in rows_cons) == 0
    finally:
        conn.close()
        reg.db.close()


def test_regression_proration_weight_override_and_splitting_edge_cases(tmp_path: Path) -> None:
    """Proration weight_override_milli and 0-resident late fees preserve conservation."""
    rooms = [RoomSpec("r1", 1000), RoomSpec("r2", 1000)]

    # weight_override_milli > room_weight with vacant room
    for policy in ("charge_house_fund", "charge_landlord"):
        p_over = compute_day_by_day_proration(
            period_start="2026-01-01",
            period_end="2026-01-10",
            rooms=rooms,
            occupancies=[
                OccupancySpec(
                    "alice", "r1", date(2026, 1, 1), date(2026, 1, 10), weight_override_milli=2500
                )
            ],
            vacancy_policy=policy,
            weight_mode="room_weight",
        )
        assert p_over.resident_fractions["alice"] == Fraction(1, 2)
        vac = (
            p_over.house_fund_fraction
            if policy == "charge_house_fund"
            else p_over.landlord_fraction
        )
        assert vac == Fraction(1, 2)

        # weight_override_milli < room_weight when ALL rooms are occupied -> 0 spurious vacancy
        p_under = compute_day_by_day_proration(
            period_start="2026-01-01",
            period_end="2026-01-10",
            rooms=rooms,
            occupancies=[
                OccupancySpec(
                    "alice", "r1", date(2026, 1, 1), date(2026, 1, 10), weight_override_milli=500
                ),
                OccupancySpec("bob", "r2", date(2026, 1, 1), date(2026, 1, 10)),
            ],
            vacancy_policy=policy,
            weight_mode="room_weight",
        )
        assert p_under.resident_fractions["alice"] == Fraction(1, 3)
        assert p_under.resident_fractions["bob"] == Fraction(2, 3)
        assert p_under.house_fund_fraction == Fraction(0)
        assert p_under.landlord_fraction == Fraction(0)

    reg, conn = _make_registry(tmp_path)
    try:
        # bps_by_resident negative-weight / >10000 bypass rejected even when sum == 10000
        _seed_house_residents_and_rooms(conn)
        b1 = _insert_bill(conn, new_charges_cents=10000)
        with pytest.raises(SplitValidationError):
            compute_bill_split(
                conn,
                bill_id=b1,
                split_strategy="percentage_bps",
                vacancy_policy="absorb_by_active",
                bps_by_resident={"alice": 15000, "bob": -5000},
            )
        with pytest.raises(SplitValidationError):
            compute_bill_split(
                conn,
                bill_id=b1,
                split_strategy="percentage_bps",
                vacancy_policy="absorb_by_active",
                bps_by_resident={"alice": 10001, "bob": -1},
            )

        # 0 active residents + non-zero late fee routes cleanly without AssertionError
        with begin_immediate(conn):
            conn.execute("UPDATE residents SET is_active = 0;")
            conn.execute("DELETE FROM occupancies;")
        b_lf = _insert_bill(
            conn,
            new_charges_cents=10000,
            adjustments_credits_cents=1500,
            period_start="2026-01-01",
            period_end="2026-01-31",
        )
        for policy in ("absorb_by_active", "charge_house_fund", "charge_landlord"):
            res_lf = compute_bill_split(
                conn,
                bill_id=b_lf,
                split_strategy="equal",
                vacancy_policy=policy,
            )
            assert sum(s.share_cents for s in res_lf.shares) == 11500
    finally:
        conn.close()
        reg.db.close()


def test_regression_fx_summary_pairing_and_move_out_settlement_conservation(tmp_path: Path) -> None:
    """get_ledger_summary pairs latest (fx_numerator, fx_denominator) and move-out conserves 5xxx == 4010+4900 & clears 2200."""
    reg, conn = _make_registry(tmp_path)
    ledger = reg.ledger
    assert isinstance(ledger, LedgerService)
    try:
        _seed_house_residents_and_rooms(conn)
        # Entry 1: USD with 150/100 (1.50); Entry 2 (later): USD with 2/1 (2.00)
        from sharehouse.ledger.service import LedgerLineInput

        with begin_immediate(conn):
            ledger._post_entry_in_tx(
                conn,
                house_id="default",
                entry_type="PAYMENT_INFLOW",
                currency="USD",
                base_currency="AUD",
                fx_numerator=150,
                fx_denominator=100,
                effective_date="2026-01-01",
                created_by_ha_user_id="ha-alice",
                auth_channel="ingress",
                memo="USD inflow 1",
                idempotency_key="usd_1",
                lines=[
                    LedgerLineInput(account_code="1010", debit_cents=1000),
                    LedgerLineInput(account_code="1100", credit_cents=1000, resident_id="bob"),
                ],
            )
            ledger._post_entry_in_tx(
                conn,
                house_id="default",
                entry_type="PAYMENT_INFLOW",
                currency="USD",
                base_currency="AUD",
                fx_numerator=2,
                fx_denominator=1,
                effective_date="2026-02-01",
                created_by_ha_user_id="ha-alice",
                auth_channel="ingress",
                memo="USD inflow 2",
                idempotency_key="usd_2",
                lines=[
                    LedgerLineInput(account_code="1010", debit_cents=1000),
                    LedgerLineInput(account_code="1100", credit_cents=1000, resident_id="bob"),
                ],
            )
        summary = ledger.get_ledger_summary(conn)
        usd_entry = next(b for b in summary["balances_by_currency"] if b["currency"] == "USD")
        assert usd_entry["virtual_house_pool_cents"] == 2000
        assert usd_entry["base_equivalent_cents"] == 4000

        # Lodge bond 112000 for Bob, then finalize move-out with 12000 deduction + prorated rent + clean-break utilities
        with begin_immediate(conn):
            ledger._post_entry_in_tx(
                conn,
                house_id="default",
                entry_type="BOND_LODGE",
                currency="AUD",
                effective_date="2025-01-01",
                created_by_ha_user_id="ha-alice",
                auth_channel="ingress",
                memo="Bob bond lodge",
                idempotency_key="bond_lodge_bob",
                lines=[
                    LedgerLineInput(account_code="1010", debit_cents=112000),
                    LedgerLineInput(account_code="2200", credit_cents=112000, resident_id="bob"),
                ],
            )

        ledger.post_move_out_settlement(
            conn,
            settlement_id="stl_test_1",
            resident_id="bob",
            house_id="default",
            currency="AUD",
            effective_date="2026-02-28",
            prorated_final_rent_cents=10000,
            prepaid_rent_refund_cents=0,
            accrued_utility_cents=5000,
            holdback_buffer_cents=0,
            kitty_refund_cents=0,
            cash_bond_refund_cents=100000,
            bond_deductions_cents=12000,
            settlement_mode="final_clean_break",
            net_cash_to_resident_cents=85000,
            actor_user_id="ha-alice",
            auth_channel="ingress",
        )
        assert (
            ledger.get_account_balance(
                conn, account_code="2200", resident_id="bob", normal_balance="CREDIT"
            )
            == 0
        )

        inv = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN ll.account_code LIKE '5%' THEN ll.debit_cents - ll.credit_cents ELSE 0 END), 0) AS exp,
                COALESCE(SUM(CASE WHEN ll.account_code IN ('4010', '4900') THEN ll.credit_cents - ll.debit_cents ELSE 0 END), 0) AS rec
            FROM ledger_lines ll
            JOIN journal_entries je ON je.id = ll.journal_entry_id
            WHERE je.is_posted = 1;
            """
        ).fetchone()
        assert int(inv["exp"]) == int(inv["rec"])
    finally:
        conn.close()
        reg.db.close()
