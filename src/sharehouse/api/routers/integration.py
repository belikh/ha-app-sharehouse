"""Phase 2 HACS Companion Integration routes (:8097 CoreIntegrationBearer ONLY)."""

from __future__ import annotations

import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    get_runtime_options,
    get_service_registry,
)
from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.ops import chores as chores_svc
from sharehouse.ops import consumables as cons_svc
from sharehouse.schemas.common import IsoDateStr
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import CallerIdentity, ensure_not_guest_expired

router = APIRouter(tags=["Integration"])


def _require_core_listener(request: Request) -> None:
    if getattr(request.state, "listener", None) != "core":
        raise ApiError(
            403,
            "core_listener_only",
            "Integration endpoints are restricted to Core Integration listener (:8097)",
        )


class AssistQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: Literal["who_owes_money", "next_bill_due", "complete_chore", "add_supply"]
    ha_user_id: str = Field(min_length=1)
    slots: dict[str, Any] = Field(default_factory=dict)


@router.get("/api/v1/integration/bootstrap")
def get_integration_bootstrap(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
) -> dict[str, Any]:
    _require_core_listener(request)
    hs = conn.execute(
        "SELECT default_currency FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    currency = str(hs["default_currency"]) if hs else options.default_currency
    res_cnt_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM residents WHERE house_id = 'default' AND is_active = 1;"
    ).fetchone()
    resident_count = int(res_cnt_row["cnt"]) if res_cnt_row else 0
    return {
        "app_slug": "sharehouse",
        "repo_slug_id": "6c1fb5b4_sharehouse",
        "default_currency": currency,
        "resident_count": resident_count,
        "capabilities": [
            "calendar",
            "todo",
            "assist",
            "energy_backfill",
            "events",
        ],
    }


@router.get("/api/v1/integration/energy-backfill")
def get_integration_energy_backfill(
    request: Request,
    since_date: IsoDateStr | None = Query(default=None),
    category: Literal["electricity", "gas", "water"] | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_core_listener(request)
    clauses: list[str] = [
        "house_id = 'default'",
        "category IN ('electricity', 'gas', 'water')",
        "status IN ('APPROVED', 'PAID_ZERO', 'PARTIALLY_PAID', 'PAID')",
        "period_start IS NOT NULL",
        "period_end IS NOT NULL",
    ]
    params: list[Any] = []
    if since_date is not None:
        clauses.append("period_end >= ?")
        params.append(since_date)
    if category is not None:
        clauses.append("category = ?")
        params.append(category)

    rows = conn.execute(
        f"""
        SELECT id, category, period_start, period_end, new_charges_cents, currency,
               meter_read_type, usage_quantity, usage_unit
        FROM bills
        WHERE {" AND ".join(clauses)}
        ORDER BY period_start ASC, id ASC;
        """,
        tuple(params),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        usage = (
            {"quantity": float(r["usage_quantity"]), "unit": str(r["usage_unit"])}
            if r["usage_quantity"] is not None and r["usage_unit"] is not None
            else None
        )
        result.append(
            {
                "bill_id": str(r["id"]),
                "category": str(r["category"]),
                "period_start": str(r["period_start"]),
                "period_end": str(r["period_end"]),
                "new_charges_cents": int(r["new_charges_cents"]),
                "currency": str(r["currency"]),
                "meter_read_type": str(r["meter_read_type"]),
                "usage": usage,
            }
        )
    return result


@router.post("/api/v1/integration/assist-query")
async def execute_assist_query(
    request: Request,
    body: AssistQueryRequest,
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    _require_core_listener(request)

    res = conn.execute(
        """
        SELECT id, display_name, role, is_active, expires_at
        FROM residents
        WHERE ha_user_id = ?;
        """,
        (body.ha_user_id,),
    ).fetchone()
    if res is None or int(res["is_active"]) == 0:
        raise ApiError(403, "resident_not_linked", "HA user is not linked to an active resident")

    role = str(res["role"])
    resident_id = str(res["id"])
    display_name = str(res["display_name"])

    if role == "guest":
        ident = CallerIdentity(
            resident_id=resident_id,
            display_name=display_name,
            role="guest",
            ha_user_id=body.ha_user_id,
            auth_channel="system_scheduler",
            is_active=True,
            expires_at=res["expires_at"],
        )
        ensure_not_guest_expired(ident)
        if body.intent in {"who_owes_money", "next_bill_due", "add_supply"}:
            raise ApiError(403, "forbidden_role", f"Guests cannot execute intent {body.intent!r}")
    elif role == "former_tenant":
        raise ApiError(403, "forbidden_role", "Former tenants cannot execute Assist voice intents")

    hs = conn.execute(
        "SELECT default_currency FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    currency = str(hs["default_currency"]) if hs else "AUD"

    if body.intent == "who_owes_money":
        bal_rows = conn.execute(
            """
            SELECT r.id, r.display_name,
                   COALESCE(SUM(ll.debit_cents), 0) - COALESCE(SUM(ll.credit_cents), 0) AS bal
            FROM residents r
            LEFT JOIN ledger_lines ll ON ll.resident_id = r.id AND ll.account_code = '1100'
            LEFT JOIN journal_entries je ON je.id = ll.journal_entry_id AND je.is_posted = 1
            WHERE r.house_id = 'default' AND r.is_active = 1 AND r.role IN ('admin', 'member')
            GROUP BY r.id, r.display_name
            ORDER BY r.display_name ASC;
            """
        ).fetchall()
        owing: list[dict[str, Any]] = [
            {
                "resident_id": str(r["id"]),
                "display_name": str(r["display_name"]),
                "balance_cents": int(r["bal"]),
            }
            for r in bal_rows
            if int(r["bal"]) > 0
        ]
        if not owing:
            return {
                "speech": "Everyone in the house is all settled up right now.",
                "handled": True,
                "data": {"balances": []},
            }
        parts = [
            f"{o['display_name']} owes {currency} {int(o['balance_cents']) // 100}.{int(o['balance_cents']) % 100:02d}"
            for o in owing
        ]
        return {
            "speech": "Current house balances: " + "; ".join(parts) + ".",
            "handled": True,
            "data": {"balances": owing},
        }

    if body.intent == "next_bill_due":
        b = conn.execute(
            """
            SELECT id, vendor_name, category, due_date, total_amount_due_cents, currency
            FROM bills
            WHERE house_id = 'default' AND status IN ('APPROVED', 'PARTIALLY_PAID') AND due_date IS NOT NULL
            ORDER BY due_date ASC LIMIT 1;
            """
        ).fetchone()
        if b is None:
            return {
                "speech": "There are no upcoming approved bills due right now.",
                "handled": True,
                "data": {},
            }
        amt = int(b["total_amount_due_cents"])
        return {
            "speech": f"The next bill due is {b['vendor_name']} ({b['category']}) for {b['currency']} {amt // 100}.{amt % 100:02d} on {b['due_date']}.",
            "handled": True,
            "data": {
                "bill_id": str(b["id"]),
                "vendor_name": str(b["vendor_name"]),
                "due_date": str(b["due_date"]),
                "total_amount_due_cents": amt,
                "currency": str(b["currency"]),
            },
        }

    if body.intent == "complete_chore":
        chore_hint = str(body.slots.get("chore_name") or "").strip().lower()
        occs = conn.execute(
            """
            SELECT ca.id, ca.assigned_resident_id, c.name
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            WHERE ca.status IN ('DUE', 'OVERDUE_GENTLE', 'SCHEDULED', 'SNOOZED', 'SWAPPED')
            ORDER BY ca.due_at ASC;
            """
        ).fetchall()
        match_occ = None
        for o in occs:
            if role == "guest" and o["assigned_resident_id"] != resident_id:
                continue
            if chore_hint and chore_hint in str(o["name"]).lower():
                match_occ = o
                break
            if not chore_hint and o["assigned_resident_id"] == resident_id:
                match_occ = o
                break
        if match_occ is None:
            return {
                "speech": "I couldn't find a matching open chore to complete.",
                "handled": False,
                "data": {},
            }
        completed = await chores_svc.complete_chore_occurrence(
            conn,
            occurrence_id=str(match_occ["id"]),
            completed_by_resident_id=resident_id,
            channel="assist",
            actor_ha_user_id=body.ha_user_id,
            actor_display_name=display_name,
            auth_channel="system_scheduler",
            event_bus=registry.event_bus,
            audit=audit,
        )
        return {
            "speech": f"Marked {completed['chore_name']} as done. Thanks, {display_name}!",
            "handled": True,
            "data": {"occurrence_id": completed["id"], "chore_name": completed["chore_name"]},
        }

    # add_supply
    item_name = str(body.slots.get("item") or "").strip()
    if not item_name:
        raise ApiError(400, "missing_item", "slots.item is required for add_supply")
    created = await cons_svc.create_consumable(
        conn,
        name=item_name[:160],
        added_by_resident_id=resident_id,
        core_client=registry.extra.get("core_client"),
    )
    return {
        "speech": f"Added {created['name']} to the shared supplies list.",
        "handled": True,
        "data": {"consumable_id": created["id"], "name": created["name"]},
    }
