"""Peer chore rotation, effort-normalized fairness, 8-state FSM, swap compensation & thanks."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from typing import Any

from sharehouse.db.engine import begin_immediate
from sharehouse.security.audit import AuditLogger
from sharehouse.security.vault import VaultLockedError


class ChoreError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _utc_iso(dt: datetime | None = None) -> str:
    target = dt or _utc_now()
    return target.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _best_effort_audit(
    audit: AuditLogger | None,
    conn: sqlite3.Connection,
    *,
    actor_ha_user_id: str | None,
    actor_resident_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    action: str,
    entity_type: str,
    entity_id: str,
    diff: dict[str, Any],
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
            in_existing_transaction=True,
        )


def _row_to_chore(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "description": row["description"],
        "effort_points": int(row["effort_points"]),
        "assignment_mode": str(row["assignment_mode"]),
        "recurrence_rrule": row["recurrence_rrule"],
        "schedule_type": str(row["schedule_type"]),
        "after_completion_days": row["after_completion_days"],
        "ha_trigger_entity_id": row["ha_trigger_entity_id"],
        "ha_trigger_state": row["ha_trigger_state"],
        "grace_hours": int(row["grace_hours"]),
        "excluded_resident_ids": json.loads(str(row["excluded_resident_ids_json"] or "[]")),
        "rotation_order": json.loads(str(row["rotation_order_json"] or "[]")),
        "nfc_tag_id": row["nfc_tag_id"],
        "is_active": bool(int(row["is_active"])),
    }


def _row_to_occurrence(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    acks = conn.execute(
        """
        SELECT id, from_resident_id, emoji, note, created_at
        FROM chore_acknowledgements
        WHERE chore_assignment_id = ?
        ORDER BY created_at ASC;
        """,
        (str(row["id"]),),
    ).fetchall()
    return {
        "id": str(row["id"]),
        "chore_id": str(row["chore_id"]),
        "chore_name": str(row["chore_name"]),
        "assigned_resident_id": row["assigned_resident_id"],
        "due_at": str(row["due_at"]),
        "effort_points_snapshot": int(row["effort_points_snapshot"]),
        "status": str(row["status"]),
        "completed_at": row["completed_at"],
        "acknowledgements": [
            {
                "id": str(a["id"]),
                "from_resident_id": str(a["from_resident_id"]),
                "emoji": str(a["emoji"]),
                "note": a["note"],
                "created_at": str(a["created_at"]),
            }
            for a in acks
        ],
    }


def _is_resident_away(row: sqlite3.Row, today_str: str) -> bool:
    if int(row["away_mode_active"]) == 1:
        away_from = row["away_from"]
        away_until = row["away_until"]
        if away_from and away_until:
            return str(away_from) <= today_str <= str(away_until)
        if away_from and not away_until:
            return today_str >= str(away_from)
        return True
    return False


def _resident_active_days(conn: sqlite3.Connection, resident_id: str, window_days: int = 90) -> int:
    end_d = _utc_now().date()
    start_d = end_d - timedelta(days=window_days - 1)
    rows = conn.execute(
        "SELECT move_in_date, move_out_date FROM occupancies WHERE resident_id = ?;",
        (resident_id,),
    ).fetchall()
    if not rows:
        return window_days
    active_dates: set[date] = set()
    for r in rows:
        m_in = date.fromisoformat(str(r["move_in_date"]))
        m_out = date.fromisoformat(str(r["move_out_date"])) if r["move_out_date"] else end_d
        cur = max(m_in, start_d)
        lim = min(m_out, end_d)
        while cur <= lim:
            active_dates.add(cur)
            cur += timedelta(days=1)
    return max(1, len(active_dates))


def pick_next_resident(
    conn: sqlite3.Connection,
    chore_row: sqlite3.Row | dict[str, Any],
    *,
    exclude_resident_id: str | None = None,
) -> str | None:
    """Select next eligible resident under round_robin, effort_normalized_least_done, or claimable_pool."""
    mode = str(chore_row["assignment_mode"])
    if mode == "claimable_pool":
        return None

    excluded = set(json.loads(str(chore_row["excluded_resident_ids_json"] or "[]")))
    if exclude_resident_id:
        excluded.add(exclude_resident_id)

    today_str = _utc_now().date().isoformat()
    res_rows = conn.execute(
        """
        SELECT id, away_mode_active, away_from, away_until
        FROM residents
        WHERE house_id = 'default' AND is_active = 1 AND role IN ('admin', 'member')
        ORDER BY created_at ASC, id ASC;
        """
    ).fetchall()
    eligible = [
        str(r["id"])
        for r in res_rows
        if str(r["id"]) not in excluded and not _is_resident_away(r, today_str)
    ]
    if not eligible:
        return None

    if mode == "round_robin":
        custom_order = [
            rid
            for rid in json.loads(str(chore_row["rotation_order_json"] or "[]"))
            if rid in eligible
        ]
        ring = custom_order if custom_order else eligible
        for rid in eligible:
            if rid not in ring:
                ring.append(rid)

        last_occ = conn.execute(
            """
            SELECT assigned_resident_id
            FROM chore_assignments
            WHERE chore_id = ? AND assigned_resident_id IS NOT NULL
            ORDER BY created_at DESC, rowid DESC LIMIT 1;
            """,
            (str(chore_row["id"]),),
        ).fetchone()
        if last_occ is None or str(last_occ["assigned_resident_id"]) not in ring:
            return ring[0]
        idx = ring.index(str(last_occ["assigned_resident_id"]))
        return ring[(idx + 1) % len(ring)]

    # effort_normalized_least_done
    cutoff_iso = _utc_iso(_utc_now() - timedelta(days=90))
    scores: list[tuple[Fraction, int, str]] = []
    for rid in eligible:
        pts_row = conn.execute(
            """
            SELECT COALESCE(SUM(effort_points_snapshot), 0) AS pts
            FROM chore_assignments
            WHERE completed_by_resident_id = ? AND status = 'COMPLETED' AND completed_at >= ?;
            """,
            (rid, cutoff_iso),
        ).fetchone()
        pts = int(pts_row["pts"]) if pts_row else 0
        active_days = _resident_active_days(conn, rid, window_days=90)
        scores.append((Fraction(pts, active_days), pts, rid))
    scores.sort(key=lambda item: (item[0], item[1], item[2]))
    return scores[0][2]


def _next_due_after(base_dt: datetime, chore_row: sqlite3.Row | dict[str, Any]) -> datetime:
    sched_type = str(chore_row["schedule_type"])
    if sched_type == "after_completion":
        days = int(chore_row["after_completion_days"] or 7)
        return base_dt + timedelta(days=days)
    rrule = str(chore_row["recurrence_rrule"] or "").upper()
    interval = 1
    for part in rrule.split(";"):
        if part.startswith("INTERVAL="):
            with contextlib.suppress(ValueError):
                interval = max(1, int(part.split("=", 1)[1]))
    if "FREQ=DAILY" in rrule:
        return base_dt + timedelta(days=interval)
    if "FREQ=MONTHLY" in rrule:
        return base_dt + timedelta(days=30 * interval)
    return base_dt + timedelta(days=7 * interval)


def list_chores(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM chores ORDER BY created_at ASC, id ASC;").fetchall()
    return [_row_to_chore(r) for r in rows]


def create_chore(
    conn: sqlite3.Connection,
    *,
    name: str,
    description: str | None,
    effort_points: int,
    assignment_mode: str,
    recurrence_rrule: str | None,
    schedule_type: str,
    after_completion_days: int | None,
    ha_trigger_entity_id: str | None,
    ha_trigger_state: str | None,
    grace_hours: int,
    excluded_resident_ids: list[str],
    rotation_order: list[str],
    nfc_tag_id: str | None,
    is_active: bool,
    actor_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    if schedule_type == "after_completion" and after_completion_days is None:
        raise ChoreError(
            400, "invalid_chore", "after_completion_days required for after_completion"
        )
    if schedule_type == "ha_state_trigger" and not ha_trigger_entity_id:
        raise ChoreError(400, "invalid_chore", "ha_trigger_entity_id required for ha_state_trigger")

    chore_id = f"chore_{uuid.uuid4().hex[:16]}"
    now = _utc_now()
    now_iso = _utc_iso(now)

    with begin_immediate(conn):
        if nfc_tag_id:
            dup = conn.execute(
                "SELECT id FROM chores WHERE nfc_tag_id = ?;", (nfc_tag_id,)
            ).fetchone()
            if dup is not None:
                raise ChoreError(409, "duplicate_nfc_tag", "NFC tag is already assigned to a chore")
        conn.execute(
            """
            INSERT INTO chores (
                id, house_id, name, description, assignment_mode, effort_points,
                recurrence_rrule, schedule_type, after_completion_days,
                ha_trigger_entity_id, ha_trigger_state, grace_hours, nfc_tag_id,
                excluded_resident_ids_json, rotation_order_json, is_active,
                created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                chore_id,
                name,
                description,
                assignment_mode,
                effort_points,
                recurrence_rrule,
                schedule_type,
                after_completion_days,
                ha_trigger_entity_id,
                ha_trigger_state,
                grace_hours,
                nfc_tag_id,
                json.dumps(excluded_resident_ids),
                json.dumps(rotation_order),
                1 if is_active else 0,
                now_iso,
                now_iso,
            ),
        )
        chore_row = conn.execute("SELECT * FROM chores WHERE id = ?;", (chore_id,)).fetchone()
        assert chore_row is not None
        if is_active and schedule_type != "ha_state_trigger":
            assignee = pick_next_resident(conn, chore_row)
            conn.execute(
                """
                INSERT INTO chore_assignments (
                    id, chore_id, assigned_resident_id, due_at, effort_points_snapshot,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'DUE', ?, ?);
                """,
                (
                    f"occ_{uuid.uuid4().hex[:16]}",
                    chore_id,
                    assignee,
                    now_iso,
                    effort_points,
                    now_iso,
                    now_iso,
                ),
            )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=actor_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="chore.created",
            entity_type="chore",
            entity_id=chore_id,
            diff={"name": name, "assignment_mode": assignment_mode, "effort_points": effort_points},
        )
    return _row_to_chore(chore_row)


def update_chore(
    conn: sqlite3.Connection,
    chore_id: str,
    patch: dict[str, Any],
    *,
    actor_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    with begin_immediate(conn):
        existing = conn.execute("SELECT * FROM chores WHERE id = ?;", (chore_id,)).fetchone()
        if existing is None:
            raise ChoreError(404, "chore_not_found", f"Chore {chore_id!r} not found")

        updates: list[str] = []
        params: list[Any] = []
        col_map = {
            "name": "name",
            "description": "description",
            "effort_points": "effort_points",
            "assignment_mode": "assignment_mode",
            "recurrence_rrule": "recurrence_rrule",
            "schedule_type": "schedule_type",
            "after_completion_days": "after_completion_days",
            "ha_trigger_entity_id": "ha_trigger_entity_id",
            "ha_trigger_state": "ha_trigger_state",
            "grace_hours": "grace_hours",
            "nfc_tag_id": "nfc_tag_id",
        }
        for key, col in col_map.items():
            if key in patch:
                updates.append(f"{col} = ?")
                params.append(patch[key])
        if "excluded_resident_ids" in patch:
            updates.append("excluded_resident_ids_json = ?")
            params.append(json.dumps(patch["excluded_resident_ids"]))
        if "rotation_order" in patch:
            updates.append("rotation_order_json = ?")
            params.append(json.dumps(patch["rotation_order"]))
        if "is_active" in patch:
            updates.append("is_active = ?")
            params.append(1 if patch["is_active"] else 0)

        if updates:
            updates.append("updated_at = ?")
            params.append(_utc_iso())
            params.append(chore_id)
            conn.execute(f"UPDATE chores SET {', '.join(updates)} WHERE id = ?;", tuple(params))

        updated = conn.execute("SELECT * FROM chores WHERE id = ?;", (chore_id,)).fetchone()
        assert updated is not None
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=actor_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="chore.updated",
            entity_type="chore",
            entity_id=chore_id,
            diff=patch,
        )
    return _row_to_chore(updated)


def delete_chore(
    conn: sqlite3.Connection,
    chore_id: str,
    *,
    actor_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> None:
    with begin_immediate(conn):
        cur = conn.execute("DELETE FROM chores WHERE id = ?;", (chore_id,))
        if cur.rowcount == 0:
            raise ChoreError(404, "chore_not_found", f"Chore {chore_id!r} not found")
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=actor_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="chore.deleted",
            entity_type="chore",
            entity_id=chore_id,
            diff={},
        )


def list_chore_occurrences(
    conn: sqlite3.Connection,
    *,
    resident_id: str | None = None,
    role: str = "member",
) -> list[dict[str, Any]]:
    if role == "guest" and resident_id is not None:
        rows = conn.execute(
            """
            SELECT ca.*, c.name AS chore_name
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            WHERE ca.assigned_resident_id = ?
            ORDER BY ca.due_at ASC, ca.id ASC;
            """,
            (resident_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT ca.*, c.name AS chore_name
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            ORDER BY ca.due_at ASC, ca.id ASC;
            """
        ).fetchall()
    return [_row_to_occurrence(conn, r) for r in rows]


def get_chore_fairness(conn: sqlite3.Connection, window_days: int = 90) -> dict[str, Any]:
    cutoff_iso = _utc_iso(_utc_now() - timedelta(days=window_days))
    residents = conn.execute(
        """
        SELECT id, display_name
        FROM residents
        WHERE house_id = 'default' AND is_active = 1 AND role IN ('admin', 'member')
        ORDER BY display_name ASC, id ASC;
        """
    ).fetchall()

    items: list[dict[str, Any]] = []
    weights: list[Fraction] = []
    for r in residents:
        rid = str(r["id"])
        pts_row = conn.execute(
            """
            SELECT COALESCE(SUM(effort_points_snapshot), 0) AS pts
            FROM chore_assignments
            WHERE completed_by_resident_id = ? AND status = 'COMPLETED' AND completed_at >= ?;
            """,
            (rid, cutoff_iso),
        ).fetchone()
        pts = int(pts_row["pts"]) if pts_row else 0
        act_days = _resident_active_days(conn, rid, window_days=window_days)
        items.append(
            {
                "resident_id": rid,
                "display_name": str(r["display_name"]),
                "effort_points_completed": pts,
                "active_days": act_days,
                "share_bps": 0,
            }
        )
        weights.append(Fraction(pts, act_days))

    total_weight = sum(weights, Fraction(0))
    if total_weight > 0 and items:
        exact = [w * 10000 / total_weight for w in weights]
        floors = [int(x) for x in exact]
        rem = 10000 - sum(floors)
        order = sorted(
            range(len(items)),
            key=lambda i: (-(exact[i] - floors[i]), items[i]["resident_id"]),
        )
        for idx in order[:rem]:
            floors[idx] += 1
        for i, item in enumerate(items):
            item["share_bps"] = floors[i]

    return {"window_days": window_days, "residents": items}


async def complete_chore_occurrence(
    conn: sqlite3.Connection,
    *,
    occurrence_id: str,
    completed_by_resident_id: str,
    channel: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    event_bus: Any = None,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    now = _utc_now()
    now_iso = _utc_iso(now)
    next_assignee: str | None = None
    event_payload: dict[str, Any] | None = None

    with begin_immediate(conn):
        occ = conn.execute(
            """
            SELECT ca.*, c.name AS chore_name, c.assignment_mode, c.schedule_type,
                   c.recurrence_rrule, c.after_completion_days, c.excluded_resident_ids_json,
                   c.rotation_order_json, c.effort_points, c.is_active
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            WHERE ca.id = ?;
            """,
            (occurrence_id,),
        ).fetchone()
        if occ is None:
            raise ChoreError(404, "occurrence_not_found", f"Occurrence {occurrence_id!r} not found")
        if str(occ["status"]) in {"COMPLETED", "SKIPPED_AWAY"}:
            raise ChoreError(
                409,
                "occurrence_already_closed",
                f"Occurrence {occurrence_id!r} is already {occ['status']}",
            )

        conn.execute(
            """
            UPDATE chore_assignments
               SET status = 'COMPLETED',
                   completed_by_resident_id = ?,
                   completed_via = ?,
                   completed_at = ?,
                   updated_at = ?
             WHERE id = ?;
            """,
            (completed_by_resident_id, channel, now_iso, now_iso, occurrence_id),
        )

        # Spawn next occurrence if chore is active and not ha_state_trigger
        if int(occ["is_active"]) == 1 and str(occ["schedule_type"]) != "ha_state_trigger":
            # Check if a future SCHEDULED/DUE occurrence already exists
            future_occ = conn.execute(
                """
                SELECT id, assigned_resident_id
                FROM chore_assignments
                WHERE chore_id = ? AND status IN ('SCHEDULED', 'DUE', 'SWAPPED') AND id != ?
                ORDER BY due_at ASC LIMIT 1;
                """,
                (str(occ["chore_id"]), occurrence_id),
            ).fetchone()
            if future_occ is not None:
                next_assignee = future_occ["assigned_resident_id"]
            else:
                chore_meta = {
                    "id": str(occ["chore_id"]),
                    "assignment_mode": str(occ["assignment_mode"]),
                    "schedule_type": str(occ["schedule_type"]),
                    "recurrence_rrule": occ["recurrence_rrule"],
                    "after_completion_days": occ["after_completion_days"],
                    "excluded_resident_ids_json": occ["excluded_resident_ids_json"],
                    "rotation_order_json": occ["rotation_order_json"],
                }
                next_assignee = pick_next_resident(conn, chore_meta)
                base_dt = (
                    now
                    if str(occ["schedule_type"]) == "after_completion"
                    else max(now, _parse_dt(str(occ["due_at"])))
                )
                next_due = _next_due_after(base_dt, chore_meta)
                conn.execute(
                    """
                    INSERT INTO chore_assignments (
                        id, chore_id, assigned_resident_id, due_at, effort_points_snapshot,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'SCHEDULED', ?, ?);
                    """,
                    (
                        f"occ_{uuid.uuid4().hex[:16]}",
                        str(occ["chore_id"]),
                        next_assignee,
                        _utc_iso(next_due),
                        int(occ["effort_points"]),
                        now_iso,
                        now_iso,
                    ),
                )

        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=completed_by_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="chore.completed",
            entity_type="chore_assignment",
            entity_id=occurrence_id,
            diff={"chore_id": str(occ["chore_id"]), "channel": channel},
        )
        updated_occ = conn.execute(
            """
            SELECT ca.*, c.name AS chore_name
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            WHERE ca.id = ?;
            """,
            (occurrence_id,),
        ).fetchone()
        assert updated_occ is not None
        result = _row_to_occurrence(conn, updated_occ)
        event_payload = {
            "chore_id": str(occ["chore_id"]),
            "occurrence_id": occurrence_id,
            "chore_name": str(occ["chore_name"]),
            "completed_by_resident_id": completed_by_resident_id,
            "completed_at": now_iso,
            "completion_channel": channel,
            "next_assigned_resident_id": next_assignee,
        }

    if event_bus is not None and event_payload is not None:
        await event_bus.emit_ha_event("sharehouse_chore_completed", event_payload)

    return result


def skip_chore_occurrence(
    conn: sqlite3.Connection,
    *,
    occurrence_id: str,
    mode: str,
    reason: str | None,
    actor_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    now = _utc_now()
    now_iso = _utc_iso(now)
    with begin_immediate(conn):
        occ = conn.execute(
            """
            SELECT ca.*, c.name AS chore_name, c.assignment_mode, c.excluded_resident_ids_json,
                   c.rotation_order_json, c.effort_points
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            WHERE ca.id = ?;
            """,
            (occurrence_id,),
        ).fetchone()
        if occ is None:
            raise ChoreError(404, "occurrence_not_found", f"Occurrence {occurrence_id!r} not found")
        if str(occ["status"]) in {"COMPLETED", "SKIPPED_AWAY"}:
            raise ChoreError(409, "occurrence_closed", "Cannot skip/snooze a closed occurrence")

        if mode in {"snooze_4h", "snooze_1d"}:
            delta = timedelta(hours=4) if mode == "snooze_4h" else timedelta(days=1)
            snooze_until = _utc_iso(now + delta)
            conn.execute(
                """
                UPDATE chore_assignments
                   SET status = 'SNOOZED', snoozed_until = ?, updated_at = ?
                 WHERE id = ?;
                """,
                (snooze_until, now_iso, occurrence_id),
            )
        elif mode == "away_skip":
            conn.execute(
                """
                UPDATE chore_assignments
                   SET status = 'SKIPPED_AWAY', updated_at = ?
                 WHERE id = ?;
                """,
                (now_iso, occurrence_id),
            )
            # Reassign to next eligible peer
            next_peer = pick_next_resident(
                conn,
                occ,
                exclude_resident_id=occ["assigned_resident_id"],
            )
            if next_peer is not None:
                conn.execute(
                    """
                    INSERT INTO chore_assignments (
                        id, chore_id, assigned_resident_id, due_at, effort_points_snapshot,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'DUE', ?, ?);
                    """,
                    (
                        f"occ_{uuid.uuid4().hex[:16]}",
                        str(occ["chore_id"]),
                        next_peer,
                        str(occ["due_at"]),
                        int(occ["effort_points"]),
                        now_iso,
                        now_iso,
                    ),
                )
        else:
            raise ChoreError(400, "invalid_skip_mode", f"Invalid skip mode: {mode!r}")

        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=actor_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action=f"chore.{mode}",
            entity_type="chore_assignment",
            entity_id=occurrence_id,
            diff={"mode": mode, "reason": reason},
        )
        updated = conn.execute(
            """
            SELECT ca.*, c.name AS chore_name
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            WHERE ca.id = ?;
            """,
            (occurrence_id,),
        ).fetchone()
        assert updated is not None
        return _row_to_occurrence(conn, updated)


def swap_chore_occurrence(
    conn: sqlite3.Connection,
    *,
    occurrence_id: str,
    action: str,
    actor_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    target_resident_id: str | None = None,
    note: str | None = None,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    now = _utc_now()
    now_iso = _utc_iso(now)

    with begin_immediate(conn):
        occ = conn.execute(
            """
            SELECT ca.*, c.name AS chore_name, c.schedule_type, c.recurrence_rrule,
                   c.after_completion_days, c.effort_points
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            WHERE ca.id = ?;
            """,
            (occurrence_id,),
        ).fetchone()
        if occ is None:
            raise ChoreError(404, "occurrence_not_found", f"Occurrence {occurrence_id!r} not found")

        if action == "request":
            if str(occ["status"]) in {"COMPLETED", "SKIPPED_AWAY", "SWAP_REQUESTED"}:
                raise ChoreError(
                    409, "invalid_swap_state", f"Cannot request swap in status {occ['status']}"
                )
            swap_id = f"swap_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO chore_swaps (
                    id, chore_assignment_id, requester_resident_id, target_resident_id,
                    status, note, expires_at, created_at
                ) VALUES (?, ?, ?, ?, 'PENDING', ?, ?, ?);
                """,
                (
                    swap_id,
                    occurrence_id,
                    actor_resident_id,
                    target_resident_id,
                    note,
                    _utc_iso(now + timedelta(hours=48)),
                    now_iso,
                ),
            )
            conn.execute(
                "UPDATE chore_assignments SET status = 'SWAP_REQUESTED', updated_at = ? WHERE id = ?;",
                (now_iso, occurrence_id),
            )
        elif action == "accept":
            if str(occ["status"]) != "SWAP_REQUESTED":
                raise ChoreError(409, "no_pending_swap", "Occurrence has no pending swap request")
            swap_row = conn.execute(
                """
                SELECT * FROM chore_swaps
                WHERE chore_assignment_id = ? AND status = 'PENDING'
                ORDER BY created_at DESC LIMIT 1;
                """,
                (occurrence_id,),
            ).fetchone()
            if swap_row is None:
                raise ChoreError(409, "no_pending_swap", "No pending swap request found")
            requester_id = str(swap_row["requester_resident_id"])
            if requester_id == actor_resident_id:
                raise ChoreError(400, "cannot_self_accept", "Cannot accept your own swap request")
            if (
                swap_row["target_resident_id"]
                and str(swap_row["target_resident_id"]) != actor_resident_id
            ):
                raise ChoreError(
                    403, "wrong_swap_target", "Swap request targeted a different resident"
                )

            # Swap current turn to acceptor and compensate next rotation slot to requester
            conn.execute(
                """
                UPDATE chore_assignments
                   SET assigned_resident_id = ?, status = 'SWAPPED', updated_at = ?
                 WHERE id = ?;
                """,
                (actor_resident_id, now_iso, occurrence_id),
            )

            next_slot = conn.execute(
                """
                SELECT id FROM chore_assignments
                WHERE chore_id = ? AND id != ? AND status = 'SCHEDULED' AND due_at >= ?
                ORDER BY due_at ASC LIMIT 1;
                """,
                (str(occ["chore_id"]), occurrence_id, str(occ["due_at"])),
            ).fetchone()
            if next_slot is not None:
                comp_id = str(next_slot["id"])
                conn.execute(
                    "UPDATE chore_assignments SET assigned_resident_id = ?, updated_at = ? WHERE id = ?;",
                    (requester_id, now_iso, comp_id),
                )
            else:
                comp_id = f"occ_{uuid.uuid4().hex[:16]}"
                next_due = _next_due_after(_parse_dt(str(occ["due_at"])), occ)
                conn.execute(
                    """
                    INSERT INTO chore_assignments (
                        id, chore_id, assigned_resident_id, due_at, effort_points_snapshot,
                        status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'SCHEDULED', ?, ?);
                    """,
                    (
                        comp_id,
                        str(occ["chore_id"]),
                        requester_id,
                        _utc_iso(next_due),
                        int(occ["effort_points"]),
                        now_iso,
                        now_iso,
                    ),
                )

            conn.execute(
                """
                UPDATE chore_swaps
                   SET status = 'ACCEPTED', accepted_by_resident_id = ?,
                       compensated_assignment_id = ?, resolved_at = ?
                 WHERE id = ?;
                """,
                (actor_resident_id, comp_id, now_iso, str(swap_row["id"])),
            )
        elif action == "decline":
            if str(occ["status"]) != "SWAP_REQUESTED":
                raise ChoreError(409, "no_pending_swap", "Occurrence has no pending swap request")
            conn.execute(
                """
                UPDATE chore_swaps
                   SET status = 'DECLINED', resolved_at = ?
                 WHERE chore_assignment_id = ? AND status = 'PENDING';
                """,
                (now_iso, occurrence_id),
            )
            conn.execute(
                "UPDATE chore_assignments SET status = 'DUE', updated_at = ? WHERE id = ?;",
                (now_iso, occurrence_id),
            )
        else:
            raise ChoreError(400, "invalid_swap_action", f"Unsupported swap action: {action!r}")

        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=actor_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action=f"chore.swap_{action}",
            entity_type="chore_assignment",
            entity_id=occurrence_id,
            diff={"action": action, "target_resident_id": target_resident_id},
        )
        updated = conn.execute(
            """
            SELECT ca.*, c.name AS chore_name
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            WHERE ca.id = ?;
            """,
            (occurrence_id,),
        ).fetchone()
        assert updated is not None
        return _row_to_occurrence(conn, updated)


def thank_chore_occurrence(
    conn: sqlite3.Connection,
    *,
    occurrence_id: str,
    from_resident_id: str,
    emoji: str = "🙏",
    note: str | None = None,
) -> dict[str, Any]:
    now_iso = _utc_iso()
    with begin_immediate(conn):
        occ = conn.execute(
            "SELECT id FROM chore_assignments WHERE id = ?;", (occurrence_id,)
        ).fetchone()
        if occ is None:
            raise ChoreError(404, "occurrence_not_found", f"Occurrence {occurrence_id!r} not found")
        existing = conn.execute(
            """
            SELECT * FROM chore_acknowledgements
            WHERE chore_assignment_id = ? AND from_resident_id = ?;
            """,
            (occurrence_id, from_resident_id),
        ).fetchone()
        if existing is not None:
            conn.execute(
                "UPDATE chore_acknowledgements SET emoji = ?, note = ? WHERE id = ?;",
                (emoji, note, str(existing["id"])),
            )
            ack_id = str(existing["id"])
        else:
            ack_id = f"ack_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO chore_acknowledgements (
                    id, chore_assignment_id, from_resident_id, emoji, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (ack_id, occurrence_id, from_resident_id, emoji, note, now_iso),
            )
        row = conn.execute(
            "SELECT * FROM chore_acknowledgements WHERE id = ?;", (ack_id,)
        ).fetchone()
        assert row is not None
        return {
            "id": str(row["id"]),
            "chore_assignment_id": str(row["chore_assignment_id"]),
            "from_resident_id": str(row["from_resident_id"]),
            "emoji": str(row["emoji"]),
            "note": row["note"],
            "created_at": str(row["created_at"]),
        }
