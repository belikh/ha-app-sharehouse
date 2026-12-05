"""30-to-90-day Virtual House Pool Cashflow Runway Forecast."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from typing import Any


def compute_virtual_house_pool_cents(conn: sqlite3.Connection, house_id: str = "default") -> int:
    """Compute VirtualHousePoolBalance from sealed 1010 House Bank ledger lines."""
    row = conn.execute(
        """
        SELECT COALESCE(SUM(ll.debit_cents), 0) - COALESCE(SUM(ll.credit_cents), 0) AS pool_cents
        FROM ledger_lines ll
        JOIN journal_entries je ON je.id = ll.journal_entry_id
        WHERE je.house_id = ? AND je.is_posted = 1 AND ll.account_code = '1010';
        """,
        (house_id,),
    ).fetchone()
    return int(row["pool_cents"]) if row is not None else 0


def _advance_recurring_date(current: date, cadence: str) -> date:
    if cadence == "weekly":
        return current + timedelta(days=7)
    if cadence == "fortnightly":
        return current + timedelta(days=14)
    if cadence == "monthly":
        month = current.month + 1
        year = current.year + (month - 1) // 12
        month = ((month - 1) % 12) + 1
        day = min(current.day, _days_in_month(year, month))
        return date(year, month, day)
    if cadence == "quarterly":
        month = current.month + 3
        year = current.year + (month - 1) // 12
        month = ((month - 1) % 12) + 1
        day = min(current.day, _days_in_month(year, month))
        return date(year, month, day)
    # annual
    year = current.year + 1
    day = min(current.day, _days_in_month(year, current.month))
    return date(year, current.month, day)


def _days_in_month(year: int, month: int) -> int:
    if month == 12:
        return 31
    return (date(year, month + 1, 1) - date(year, month, 1)).days


def compute_cashflow_forecast(
    conn: sqlite3.Connection,
    *,
    house_id: str = "default",
    horizon_days: int = 30,
    include_recurring: bool = True,
    what_if_delta_cents: int = 0,
    what_if_date: str | None = None,
    today_date: date | None = None,
) -> dict[str, Any]:
    """Project 7..90 day Virtual House Pool runway & shortfall risk without exposing MIXED_PERSONAL balances."""
    hs_row = conn.execute(
        "SELECT default_currency FROM house_settings WHERE house_id = ?;",
        (house_id,),
    ).fetchone()
    currency = str(hs_row["default_currency"]) if hs_row is not None else "AUD"

    start_date = today_date or date.today()
    end_date = start_date + timedelta(days=horizon_days)

    base_pool = compute_virtual_house_pool_cents(conn, house_id=house_id)

    parsed_what_if: date | None = None
    if what_if_date is not None:
        parsed_what_if = date.fromisoformat(what_if_date)

    starting_pool_cents = base_pool
    daily_inflows: dict[date, int] = defaultdict(int)
    daily_outflows: dict[date, int] = defaultdict(int)

    if what_if_delta_cents != 0:
        if parsed_what_if is not None and start_date <= parsed_what_if <= end_date:
            if what_if_delta_cents > 0:
                daily_inflows[parsed_what_if] += what_if_delta_cents
            else:
                daily_outflows[parsed_what_if] += abs(what_if_delta_cents)
        else:
            starting_pool_cents += what_if_delta_cents

    # Open resident receivables (inflows expected on due_date or start_date if overdue)
    split_rows = conn.execute(
        """
        SELECT bs.share_cents - bs.paid_cents AS remaining_cents,
               COALESCE(bs.due_date, b.due_date, b.issue_date) AS eff_due_date
        FROM bill_splits bs
        JOIN bills b ON b.id = bs.bill_id
        WHERE b.house_id = ?
          AND bs.target_type = 'RESIDENT'
          AND bs.status IN ('OPEN', 'PARTIALLY_PAID')
          AND b.status IN ('APPROVED', 'PARTIALLY_PAID')
          AND (bs.share_cents - bs.paid_cents) > 0;
        """,
        (house_id,),
    ).fetchall()
    for sr in split_rows:
        rem = int(sr["remaining_cents"])
        due_d = date.fromisoformat(str(sr["eff_due_date"]))
        proj_d = max(start_date, due_d)
        if proj_d <= end_date:
            daily_inflows[proj_d] += rem

    # Approved unpaid vendor bills (outflows)
    bill_rows = conn.execute(
        """
        SELECT b.id, b.vendor_name, b.due_date, b.issue_date,
               b.new_charges_cents + b.adjustments_credits_cents AS net_bill_cents
        FROM bills b
        WHERE b.house_id = ?
          AND b.status IN ('APPROVED', 'PARTIALLY_PAID')
          AND b.is_credit_note = 0;
        """,
        (house_id,),
    ).fetchall()

    at_risk_candidates: list[tuple[date, str, str, int]] = []
    for br in bill_rows:
        bill_id = str(br["id"])
        total_due = max(0, int(br["net_bill_cents"]))
        paid_row = conn.execute(
            """
            SELECT COALESCE(SUM(matched_amount_cents), 0) AS paid
            FROM reconciliation_links
            WHERE bill_id = ? AND link_type IN ('BILL_SETTLEMENT', 'AUTOPAY_REIMBURSEMENT')
              AND match_status = 'CONFIRMED';
            """,
            (bill_id,),
        ).fetchone()
        already_paid = int(paid_row["paid"]) if paid_row is not None else 0
        unpaid = max(0, total_due - already_paid)
        if unpaid <= 0:
            continue
        due_str = str(br["due_date"] or br["issue_date"])
        due_d = date.fromisoformat(due_str)
        proj_d = max(start_date, due_d)
        if proj_d <= end_date:
            daily_outflows[proj_d] += unpaid
            at_risk_candidates.append((proj_d, bill_id, str(br["vendor_name"]), unpaid))

    # Active recurring schedules
    if include_recurring:
        sched_rows = conn.execute(
            """
            SELECT id, title, cadence, next_run_date, amount_cents
            FROM recurring_schedules
            WHERE house_id = ? AND is_active = 1;
            """,
            (house_id,),
        ).fetchall()
        for sc in sched_rows:
            run_d = date.fromisoformat(str(sc["next_run_date"]))
            cadence = str(sc["cadence"])
            amt = int(sc["amount_cents"])
            while run_d < start_date:
                run_d = _advance_recurring_date(run_d, cadence)
            while run_d <= end_date:
                daily_outflows[run_d] += amt
                run_d = _advance_recurring_date(run_d, cadence)

    running = starting_pool_cents
    lowest_cents = starting_pool_cents
    lowest_date = start_date
    daily_points: list[dict[str, Any]] = []

    for day_offset in range(horizon_days + 1):
        cur_d = start_date + timedelta(days=day_offset)
        inflow = daily_inflows.get(cur_d, 0)
        outflow = daily_outflows.get(cur_d, 0)
        running = running + inflow - outflow
        if running < lowest_cents:
            lowest_cents = running
            lowest_date = cur_d
        daily_points.append(
            {
                "date": cur_d.isoformat(),
                "projected_balance_cents": running,
                "inflows_cents": inflow,
                "outflows_cents": outflow,
            }
        )

    shortfall_cents = max(0, -lowest_cents)
    at_risk_bills: list[dict[str, Any]] = []
    if shortfall_cents > 0:
        # Bills occurring on or before/after pool turns negative
        bal_by_date = {p["date"]: p["projected_balance_cents"] for p in daily_points}
        for proj_d, bill_id, vendor_name, unpaid in sorted(at_risk_candidates):
            if bal_by_date.get(proj_d.isoformat(), 0) < 0:
                at_risk_bills.append(
                    {
                        "bill_id": bill_id,
                        "vendor_name": vendor_name,
                        "due_date": proj_d.isoformat(),
                        "amount_cents": unpaid,
                    }
                )

    return {
        "currency": currency,
        "horizon_days": horizon_days,
        "starting_pool_cents": starting_pool_cents,
        "projected_lowest_cents": lowest_cents,
        "lowest_balance_date": lowest_date.isoformat(),
        "shortfall_cents": shortfall_cents,
        "daily_points": daily_points,
        "at_risk_bills": at_risk_bills,
    }
