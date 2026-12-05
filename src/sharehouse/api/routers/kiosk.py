"""Privacy-Locked Kitchen Wall-Tablet Kiosk Summary router."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends

from sharehouse.api.deps import ApiError, get_db_conn, get_runtime_options, require_any_resident
from sharehouse.config import RuntimeOptions
from sharehouse.ops import calendar_ics as cal_svc
from sharehouse.ops import chores as chores_svc
from sharehouse.ops import consumables as cons_svc
from sharehouse.ops import governance as gov_svc
from sharehouse.security.rbac import CallerIdentity

router = APIRouter(tags=["Kiosk"])


@router.get("/api/v1/kiosk/summary")
def get_kiosk_summary(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
) -> dict[str, Any]:
    if identity.role in {"guest", "former_tenant"}:
        raise ApiError(
            403, "forbidden_role", "Guests and former tenants cannot access kiosk summary"
        )

    hs = conn.execute("SELECT * FROM house_settings WHERE house_id = 'default';").fetchone()
    house_name = str(hs["house_name"]) if hs else "ShareHouse"
    bins_raw = json.loads(str(hs["bin_schedule_json"] or "[]")) if hs else []
    tonights_bins = [str(b) for b in bins_raw]

    now_utc = datetime.now(UTC)
    now_local = now_utc.astimezone(options.zoneinfo)
    today_end_utc = (
        datetime(
            now_local.year, now_local.month, now_local.day, 23, 59, 59, tzinfo=options.zoneinfo
        )
        .astimezone(UTC)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    occ_rows = conn.execute(
        """
        SELECT ca.*, c.name AS chore_name
        FROM chore_assignments ca
        JOIN chores c ON c.id = ca.chore_id
        WHERE ca.status IN ('DUE', 'OVERDUE_GENTLE', 'SNOOZED', 'SWAPPED', 'SCHEDULED')
          AND ca.due_at <= ?
        ORDER BY ca.due_at ASC, ca.id ASC;
        """,
        (today_end_utc,),
    ).fetchall()
    todays_chores = [chores_svc._row_to_occurrence(conn, r) for r in occ_rows]

    needed_rows = conn.execute(
        "SELECT * FROM consumables WHERE house_id = 'default' AND status = 'NEEDED' ORDER BY urgency DESC, created_at ASC;"
    ).fetchall()
    needed_consumables = [cons_svc._row_to_consumable(r) for r in needed_rows]

    announcements = gov_svc.list_announcements(conn, kiosk_only=True)

    start_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_7d_iso = (now_utc + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    upcoming_calendar_7d = cal_svc.list_calendar_events(conn, start=start_iso, end=end_7d_iso)

    maint_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM maintenance_tickets
        WHERE house_id = 'default' AND severity = 'urgent'
          AND status NOT IN ('RESOLVED', 'CLOSED');
        """
    ).fetchone()
    urgent_maintenance_count = int(maint_row["cnt"]) if maint_row else 0

    next_bill = conn.execute(
        """
        SELECT category, due_date, total_amount_due_cents, currency
        FROM bills
        WHERE house_id = 'default'
          AND status IN ('APPROVED', 'PARTIALLY_PAID')
          AND due_date IS NOT NULL
        ORDER BY due_date ASC LIMIT 1;
        """
    ).fetchone()
    next_bill_aggregate: dict[str, Any] | None = None
    if next_bill is not None:
        due_d = datetime.strptime(str(next_bill["due_date"]), "%Y-%m-%d").date()
        days_until = (due_d - now_local.date()).days
        next_bill_aggregate = {
            "category": str(next_bill["category"]),
            "days_until_due": days_until,
            "total_amount_cents": max(0, int(next_bill["total_amount_due_cents"])),
            "currency": str(next_bill["currency"]),
        }

    return {
        "house_name": house_name,
        "privacy_lock_active": True,
        "tonights_bins": tonights_bins,
        "todays_chores": todays_chores,
        "needed_consumables": needed_consumables,
        "announcements": announcements,
        "upcoming_calendar_7d": upcoming_calendar_7d,
        "urgent_maintenance_count": urgent_maintenance_count,
        "next_bill_aggregate": next_bill_aggregate,
    }
