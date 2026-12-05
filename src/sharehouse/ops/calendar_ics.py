"""House calendar, HA local_calendar sync, tokenized .ics feed & opt-in meal plans."""

from __future__ import annotations

import contextlib
import json
import secrets
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sharehouse.db.engine import begin_immediate
from sharehouse.ops.consumables import create_consumable
from sharehouse.security.auth_portal import sha256_hex


class CalendarError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "description": row["description"],
        "event_type": str(row["event_type"]),
        "starts_at": str(row["starts_at"]),
        "ends_at": str(row["ends_at"]),
        "all_day": bool(int(row["all_day"])),
        "visibility": str(row["visibility"]),
        "recurrence_rrule": row["recurrence_rrule"],
        "participant_resident_ids": json.loads(str(row["participant_resident_ids_json"] or "[]")),
        "color_token": row["color_token"],
        "ha_calendar_event_uid": row["ha_calendar_event_uid"],
    }


def list_calendar_events(
    conn: sqlite3.Connection,
    *,
    start: str | None = None,
    end: str | None = None,
    role: str = "member",
) -> list[dict[str, Any]]:
    clauses: list[str] = ["house_id = 'default'"]
    params: list[Any] = []
    if role == "guest":
        clauses.append("visibility = 'PUBLIC_GUEST'")
    if start is not None:
        clauses.append("ends_at >= ?")
        params.append(start)
    if end is not None:
        clauses.append("starts_at <= ?")
        params.append(end)
    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"SELECT * FROM house_calendar_events WHERE {where_sql} ORDER BY starts_at ASC, id ASC;",
        tuple(params),
    ).fetchall()
    return [_row_to_event(r) for r in rows]


async def _push_ha_calendar_create(
    core_client: Any,
    entity_id: str,
    *,
    title: str,
    description: str | None,
    starts_at: str,
    ends_at: str,
    all_day: bool,
    rrule: str | None,
) -> str | None:
    if core_client is None or not entity_id:
        return None
    with contextlib.suppress(Exception):
        if all_day:
            await core_client.calendar_create_event(
                entity_id,
                summary=title,
                start_date=starts_at[:10],
                end_date=ends_at[:10],
                description=description,
                rrule=rrule,
            )
        else:
            await core_client.calendar_create_event(
                entity_id,
                summary=title,
                start_date_time=starts_at,
                end_date_time=ends_at,
                description=description,
                rrule=rrule,
            )
        events = await core_client.calendar_list_events(entity_id, start=starts_at, end=ends_at)
        for ev in events:
            if str(ev.get("summary") or "") == title and ev.get("uid"):
                return str(ev["uid"])
    return None


async def create_calendar_event(
    conn: sqlite3.Connection,
    *,
    title: str,
    description: str | None,
    event_type: str,
    starts_at: str,
    ends_at: str,
    all_day: bool,
    visibility: str,
    recurrence_rrule: str | None,
    participant_resident_ids: list[str],
    color_token: str | None,
    created_by_resident_id: str,
    core_client: Any = None,
) -> dict[str, Any]:
    if ends_at < starts_at:
        raise CalendarError(400, "invalid_date_range", "ends_at must be >= starts_at")

    ev_id = f"cal_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    ha_cal_entity: str | None = None

    with begin_immediate(conn):
        hs = conn.execute(
            "SELECT ha_calendar_entity_id FROM house_settings WHERE house_id = 'default';"
        ).fetchone()
        if hs and hs["ha_calendar_entity_id"]:
            ha_cal_entity = str(hs["ha_calendar_entity_id"])

        conn.execute(
            """
            INSERT INTO house_calendar_events (
                id, house_id, title, description, event_type, starts_at, ends_at,
                all_day, visibility, recurrence_rrule, participant_resident_ids_json,
                color_token, ha_calendar_entity_id, created_by_resident_id,
                created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                ev_id,
                title,
                description,
                event_type,
                starts_at,
                ends_at,
                1 if all_day else 0,
                visibility,
                recurrence_rrule,
                json.dumps(participant_resident_ids),
                color_token,
                ha_cal_entity,
                created_by_resident_id,
                now_iso,
                now_iso,
            ),
        )

    if ha_cal_entity and core_client is not None:
        uid = await _push_ha_calendar_create(
            core_client,
            ha_cal_entity,
            title=title,
            description=description,
            starts_at=starts_at,
            ends_at=ends_at,
            all_day=all_day,
            rrule=recurrence_rrule,
        )
        if uid:
            with begin_immediate(conn):
                conn.execute(
                    "UPDATE house_calendar_events SET ha_calendar_event_uid = ? WHERE id = ?;",
                    (uid, ev_id),
                )

    row = conn.execute("SELECT * FROM house_calendar_events WHERE id = ?;", (ev_id,)).fetchone()
    assert row is not None
    return _row_to_event(row)


async def update_calendar_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    patch: dict[str, Any],
    core_client: Any = None,
) -> dict[str, Any]:
    existing = conn.execute(
        "SELECT * FROM house_calendar_events WHERE id = ?;", (event_id,)
    ).fetchone()
    if existing is None:
        raise CalendarError(404, "event_not_found", f"Calendar event {event_id!r} not found")

    new_starts = str(patch.get("starts_at", existing["starts_at"]))
    new_ends = str(patch.get("ends_at", existing["ends_at"]))
    if new_ends < new_starts:
        raise CalendarError(400, "invalid_date_range", "ends_at must be >= starts_at")

    old_uid = existing["ha_calendar_event_uid"]
    ha_entity = existing["ha_calendar_entity_id"]
    if core_client is not None and ha_entity and old_uid:
        with contextlib.suppress(Exception):
            await core_client.calendar_delete_event(str(ha_entity), str(old_uid))

    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        updates: list[str] = []
        params: list[Any] = []
        for field in (
            "title",
            "description",
            "event_type",
            "starts_at",
            "ends_at",
            "visibility",
            "recurrence_rrule",
            "color_token",
        ):
            if field in patch:
                updates.append(f"{field} = ?")
                params.append(patch[field])
        if "all_day" in patch:
            updates.append("all_day = ?")
            params.append(1 if patch["all_day"] else 0)
        if "participant_resident_ids" in patch:
            updates.append("participant_resident_ids_json = ?")
            params.append(json.dumps(patch["participant_resident_ids"]))
        if updates:
            updates.append("updated_at = ?")
            params.append(now_iso)
            params.append(event_id)
            conn.execute(
                f"UPDATE house_calendar_events SET {', '.join(updates)} WHERE id = ?;",
                tuple(params),
            )

    updated = conn.execute(
        "SELECT * FROM house_calendar_events WHERE id = ?;", (event_id,)
    ).fetchone()
    assert updated is not None

    if core_client is not None and ha_entity:
        new_uid = await _push_ha_calendar_create(
            core_client,
            str(ha_entity),
            title=str(updated["title"]),
            description=updated["description"],
            starts_at=str(updated["starts_at"]),
            ends_at=str(updated["ends_at"]),
            all_day=bool(int(updated["all_day"])),
            rrule=updated["recurrence_rrule"],
        )
        if new_uid:
            with begin_immediate(conn):
                conn.execute(
                    "UPDATE house_calendar_events SET ha_calendar_event_uid = ? WHERE id = ?;",
                    (new_uid, event_id),
                )
            updated = conn.execute(
                "SELECT * FROM house_calendar_events WHERE id = ?;", (event_id,)
            ).fetchone()
            assert updated is not None

    return _row_to_event(updated)


async def delete_calendar_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    core_client: Any = None,
) -> None:
    row = conn.execute(
        "SELECT ha_calendar_entity_id, ha_calendar_event_uid FROM house_calendar_events WHERE id = ?;",
        (event_id,),
    ).fetchone()
    if row is None:
        raise CalendarError(404, "event_not_found", f"Calendar event {event_id!r} not found")

    if core_client is not None and row["ha_calendar_entity_id"] and row["ha_calendar_event_uid"]:
        with contextlib.suppress(Exception):
            await core_client.calendar_delete_event(
                str(row["ha_calendar_entity_id"]), str(row["ha_calendar_event_uid"])
            )

    with begin_immediate(conn):
        conn.execute("DELETE FROM house_calendar_events WHERE id = ?;", (event_id,))


async def sync_inbound_ha_calendar(
    conn: sqlite3.Connection,
    *,
    core_client: Any,
) -> int:
    """Reconcile events added/edited in HA local_calendar into house_calendar_events by uid."""
    hs = conn.execute(
        "SELECT ha_calendar_entity_id FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    if hs is None or not hs["ha_calendar_entity_id"]:
        return 0
    entity_id = str(hs["ha_calendar_entity_id"])
    now = datetime.now(UTC)
    start = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        ha_events = await core_client.calendar_list_events(entity_id, start=start, end=end)
    except Exception:
        return 0

    synced = 0
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        for ev in ha_events:
            uid = str(ev.get("uid") or "").strip()
            if not uid:
                continue
            summary = str(ev.get("summary") or "").strip()
            if not summary:
                continue
            start_raw = ev.get("start")
            end_raw = ev.get("end")
            if isinstance(start_raw, dict):
                s_val = str(start_raw.get("dateTime") or start_raw.get("date") or start)
                all_day = 1 if "date" in start_raw and "dateTime" not in start_raw else 0
            else:
                s_val = str(start_raw or start)
                all_day = 1 if len(s_val) == 10 else 0
            if isinstance(end_raw, dict):
                e_val = str(end_raw.get("dateTime") or end_raw.get("date") or s_val)
            else:
                e_val = str(end_raw or s_val)
            if len(s_val) == 10:
                s_val = f"{s_val}T00:00:00Z"
            if len(e_val) == 10:
                e_val = f"{e_val}T23:59:59Z"

            existing = conn.execute(
                "SELECT id FROM house_calendar_events WHERE ha_calendar_event_uid = ?;", (uid,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO house_calendar_events (
                        id, house_id, title, description, event_type, starts_at, ends_at,
                        all_day, visibility, ha_calendar_entity_id, ha_calendar_event_uid,
                        created_at, updated_at
                    ) VALUES (?, 'default', ?, ?, 'other', ?, ?, ?, 'HOUSE', ?, ?, ?, ?);
                    """,
                    (
                        f"cal_{uuid.uuid4().hex[:16]}",
                        summary[:200],
                        ev.get("description"),
                        s_val,
                        e_val,
                        all_day,
                        entity_id,
                        uid,
                        now_iso,
                        now_iso,
                    ),
                )
                synced += 1
    return synced


# -----------------------------------------------------------------------------
# Tokenized Outbound .ics Subscriptions & RFC 5545 Feed
# -----------------------------------------------------------------------------
def _row_to_subscription(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "resident_id": str(row["resident_id"]),
        "include_bills": bool(int(row["include_bills"])),
        "include_chores": bool(int(row["include_chores"])),
        "include_meals": bool(int(row["include_meals"])),
        "is_active": bool(int(row["is_active"])),
        "last_accessed_at": row["last_accessed_at"],
        "created_at": str(row["created_at"]),
    }


def list_calendar_subscriptions(
    conn: sqlite3.Connection, *, resident_id: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM calendar_subscriptions WHERE resident_id = ? ORDER BY created_at DESC;",
        (resident_id,),
    ).fetchall()
    return [_row_to_subscription(r) for r in rows]


def create_calendar_subscription(
    conn: sqlite3.Connection,
    *,
    resident_id: str,
    include_bills: bool = True,
    include_chores: bool = True,
    include_meals: bool = False,
) -> dict[str, Any]:
    sub_id = f"csub_{uuid.uuid4().hex[:16]}"
    raw_token = secrets.token_urlsafe(32)
    token_hash = sha256_hex(raw_token)
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO calendar_subscriptions (
                id, house_id, resident_id, token_sha256,
                include_bills, include_chores, include_meals,
                is_active, created_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, 1, ?);
            """,
            (
                sub_id,
                resident_id,
                token_hash,
                1 if include_bills else 0,
                1 if include_chores else 0,
                1 if include_meals else 0,
                now_iso,
            ),
        )
        row = conn.execute(
            "SELECT * FROM calendar_subscriptions WHERE id = ?;", (sub_id,)
        ).fetchone()
        assert row is not None
        return {
            "subscription": _row_to_subscription(row),
            "feed_url": f"/api/v1/calendar/feed.ics?token={raw_token}",
        }


def revoke_calendar_subscription(
    conn: sqlite3.Connection,
    *,
    subscription_id: str,
    caller_resident_id: str,
    caller_role: str,
) -> None:
    with begin_immediate(conn):
        row = conn.execute(
            "SELECT resident_id FROM calendar_subscriptions WHERE id = ?;", (subscription_id,)
        ).fetchone()
        if row is None:
            raise CalendarError(404, "subscription_not_found", "Calendar subscription not found")
        if caller_role != "admin" and str(row["resident_id"]) != caller_resident_id:
            raise CalendarError(403, "forbidden", "Cannot revoke another resident's subscription")
        conn.execute(
            "UPDATE calendar_subscriptions SET is_active = 0 WHERE id = ?;", (subscription_id,)
        )


def _ics_escape(val: str) -> str:
    return val.replace("\\", "\\\\").replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")


def _ics_dt(raw: str) -> str:
    # Convert ISO timestamp to YYYYMMDDTHHMMSSZ
    cleaned = raw.strip()
    if len(cleaned) == 10:
        return cleaned.replace("-", "")
    dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def render_ics_feed(conn: sqlite3.Connection, raw_token: str) -> str:
    """Render read-only RFC 5545 .ics calendar feed (zero private financial balances)."""
    if len(raw_token) < 32:
        raise CalendarError(401, "invalid_feed_token", "Invalid calendar feed token")

    token_hash = sha256_hex(raw_token)
    sub = conn.execute(
        """
        SELECT cs.*, r.role, r.is_active AS resident_active
        FROM calendar_subscriptions cs
        JOIN residents r ON r.id = cs.resident_id
        WHERE cs.token_sha256 = ? AND cs.is_active = 1;
        """,
        (token_hash,),
    ).fetchone()
    if sub is None or int(sub["resident_active"]) == 0:
        raise CalendarError(401, "invalid_feed_token", "Invalid or revoked calendar feed token")

    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        conn.execute(
            "UPDATE calendar_subscriptions SET last_accessed_at = ? WHERE id = ?;",
            (now_iso, str(sub["id"])),
        )

    hs = conn.execute(
        "SELECT house_name FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    house_name = str(hs["house_name"]) if hs else "ShareHouse"

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ShareHouse//HA App 1.0//EN",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_ics_escape(house_name)}",
    ]
    dtstamp = _ics_dt(now_iso)

    vis_filter = "AND visibility = 'PUBLIC_GUEST'" if str(sub["role"]) == "guest" else ""
    events = conn.execute(
        f"SELECT * FROM house_calendar_events WHERE house_id = 'default' {vis_filter} ORDER BY starts_at ASC;"
    ).fetchall()
    for ev in events:
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:ev-{ev['id']}@sharehouse.local",
                f"DTSTAMP:{dtstamp}",
                f"DTSTART:{_ics_dt(str(ev['starts_at']))}",
                f"DTEND:{_ics_dt(str(ev['ends_at']))}",
                f"SUMMARY:{_ics_escape(str(ev['title']))}",
            ]
        )
        if ev["description"]:
            lines.append(f"DESCRIPTION:{_ics_escape(str(ev['description']))}")
        lines.append("END:VEVENT")

    if int(sub["include_chores"]) == 1 and str(sub["role"]) != "former_tenant":
        chores = conn.execute(
            """
            SELECT ca.id, ca.due_at, c.name, r.display_name
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            LEFT JOIN residents r ON r.id = ca.assigned_resident_id
            WHERE ca.status IN ('SCHEDULED', 'DUE', 'SNOOZED', 'OVERDUE_GENTLE', 'SWAPPED');
            """
        ).fetchall()
        for ch in chores:
            who = str(ch["display_name"]) if ch["display_name"] else "Unclaimed"
            chore_summary = f"Chore: {ch['name']} ({who})"
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:chore-{ch['id']}@sharehouse.local",
                    f"DTSTAMP:{dtstamp}",
                    f"DTSTART:{_ics_dt(str(ch['due_at']))}",
                    f"SUMMARY:{_ics_escape(chore_summary)}",
                    "END:VEVENT",
                ]
            )

    if int(sub["include_bills"]) == 1 and str(sub["role"]) in {"admin", "member"}:
        # Titles & due dates ONLY — zero private balances or bank account numbers
        bills = conn.execute(
            """
            SELECT id, vendor_name, category, due_date
            FROM bills
            WHERE status IN ('APPROVED', 'PARTIALLY_PAID') AND due_date IS NOT NULL;
            """
        ).fetchall()
        for b in bills:
            bill_summary = f"Bill Due: {b['vendor_name']} ({b['category']})"
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:bill-{b['id']}@sharehouse.local",
                    f"DTSTAMP:{dtstamp}",
                    f"DTSTART;VALUE=DATE:{str(b['due_date']).replace('-', '')}",
                    f"SUMMARY:{_ics_escape(bill_summary)}",
                    "END:VEVENT",
                ]
            )

    if int(sub["include_meals"]) == 1 and str(sub["role"]) in {"admin", "member"}:
        meals = conn.execute(
            "SELECT id, meal_date, meal_slot, title FROM meal_plans ORDER BY meal_date ASC;"
        ).fetchall()
        for m in meals:
            meal_summary = f"{str(m['meal_slot']).title()}: {m['title']}"
            lines.extend(
                [
                    "BEGIN:VEVENT",
                    f"UID:meal-{m['id']}@sharehouse.local",
                    f"DTSTAMP:{dtstamp}",
                    f"DTSTART;VALUE=DATE:{str(m['meal_date']).replace('-', '')}",
                    f"SUMMARY:{_ics_escape(meal_summary)}",
                    "END:VEVENT",
                ]
            )

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


# -----------------------------------------------------------------------------
# Opt-in Shared Meal Plans -> Supplies Sync
# -----------------------------------------------------------------------------
def _row_to_meal(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "meal_date": str(row["meal_date"]),
        "meal_slot": str(row["meal_slot"]),
        "title": str(row["title"]),
        "cook_resident_id": row["cook_resident_id"],
        "participant_resident_ids": json.loads(str(row["participant_resident_ids_json"] or "[]")),
        "ingredients": json.loads(str(row["ingredients_json"] or "[]")),
        "recipe_url": row["recipe_url"],
        "linked_bill_id": row["linked_bill_id"],
        "notes": row["notes"],
    }


def list_meal_plans(
    conn: sqlite3.Connection,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = ["house_id = 'default'"]
    params: list[Any] = []
    if from_date:
        clauses.append("meal_date >= ?")
        params.append(from_date)
    if to_date:
        clauses.append("meal_date <= ?")
        params.append(to_date)
    rows = conn.execute(
        f"SELECT * FROM meal_plans WHERE {' AND '.join(clauses)} ORDER BY meal_date ASC, id ASC;",
        tuple(params),
    ).fetchall()
    return [_row_to_meal(r) for r in rows]


def create_meal_plan(
    conn: sqlite3.Connection,
    *,
    meal_date: str,
    meal_slot: str,
    title: str,
    cook_resident_id: str | None,
    participant_resident_ids: list[str],
    ingredients: list[str],
    recipe_url: str | None,
    notes: str | None,
) -> dict[str, Any]:
    meal_id = f"meal_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO meal_plans (
                id, house_id, meal_date, meal_slot, title, cook_resident_id,
                participant_resident_ids_json, ingredients_json, recipe_url,
                notes, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                meal_id,
                meal_date,
                meal_slot,
                title,
                cook_resident_id,
                json.dumps(participant_resident_ids),
                json.dumps(ingredients),
                recipe_url,
                notes,
                now_iso,
                now_iso,
            ),
        )
        row = conn.execute("SELECT * FROM meal_plans WHERE id = ?;", (meal_id,)).fetchone()
        assert row is not None
        return _row_to_meal(row)


def update_meal_plan(
    conn: sqlite3.Connection,
    *,
    meal_id: str,
    patch: dict[str, Any],
) -> dict[str, Any]:
    with begin_immediate(conn):
        row = conn.execute("SELECT * FROM meal_plans WHERE id = ?;", (meal_id,)).fetchone()
        if row is None:
            raise CalendarError(404, "meal_not_found", f"Meal plan {meal_id!r} not found")
        updates: list[str] = []
        params: list[Any] = []
        for field in (
            "meal_date",
            "meal_slot",
            "title",
            "cook_resident_id",
            "recipe_url",
            "linked_bill_id",
            "notes",
        ):
            if field in patch:
                updates.append(f"{field} = ?")
                params.append(patch[field])
        if "participant_resident_ids" in patch:
            updates.append("participant_resident_ids_json = ?")
            params.append(json.dumps(patch["participant_resident_ids"]))
        if "ingredients" in patch:
            updates.append("ingredients_json = ?")
            params.append(json.dumps(patch["ingredients"]))
        if updates:
            updates.append("updated_at = ?")
            params.append(_utc_now_iso())
            params.append(meal_id)
            conn.execute(f"UPDATE meal_plans SET {', '.join(updates)} WHERE id = ?;", tuple(params))
        updated = conn.execute("SELECT * FROM meal_plans WHERE id = ?;", (meal_id,)).fetchone()
        assert updated is not None
        return _row_to_meal(updated)


def delete_meal_plan(conn: sqlite3.Connection, meal_id: str) -> None:
    with begin_immediate(conn):
        cur = conn.execute("DELETE FROM meal_plans WHERE id = ?;", (meal_id,))
        if cur.rowcount == 0:
            raise CalendarError(404, "meal_not_found", f"Meal plan {meal_id!r} not found")


async def push_meal_ingredients_to_supplies(
    conn: sqlite3.Connection,
    *,
    meal_id: str,
    caller_resident_id: str,
    core_client: Any = None,
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM meal_plans WHERE id = ?;", (meal_id,)).fetchone()
    if row is None:
        raise CalendarError(404, "meal_not_found", f"Meal plan {meal_id!r} not found")
    ingredients: list[str] = json.loads(str(row["ingredients_json"] or "[]"))
    item_ids: list[str] = []
    for ing in ingredients:
        name = str(ing).strip()
        if not name:
            continue
        created = await create_consumable(
            conn,
            name=name[:160],
            category="meal_ingredients",
            added_by_resident_id=caller_resident_id,
            core_client=core_client,
        )
        item_ids.append(str(created["id"]))
    return {"added_count": len(item_ids), "item_ids": item_ids}
