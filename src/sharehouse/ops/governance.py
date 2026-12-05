"""Household governance: versioned rules, announcements, polls (named/anonymous), condition reports & checklists."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any

from sharehouse.db.engine import begin_immediate
from sharehouse.security.audit import AuditLogger
from sharehouse.security.vault import VaultLockedError


class GovernanceError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(raw: str) -> datetime:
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


# -----------------------------------------------------------------------------
# Versioned House Rules
# -----------------------------------------------------------------------------
def _row_to_rules_doc(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    acks = conn.execute(
        """
        SELECT resident_id, acknowledged_at
        FROM house_rule_acknowledgements
        WHERE house_rule_id = ?
        ORDER BY acknowledged_at ASC;
        """,
        (str(row["id"]),),
    ).fetchall()
    return {
        "id": str(row["id"]),
        "version": int(row["version"]),
        "title": str(row["title"]),
        "body_markdown": str(row["body_markdown"]),
        "is_current": bool(int(row["is_current"])),
        "created_at": str(row["created_at"]),
        "acknowledgements": [
            {
                "resident_id": str(a["resident_id"]),
                "acknowledged_at": str(a["acknowledged_at"]),
            }
            for a in acks
        ],
    }


def get_current_house_rules(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM house_rules WHERE house_id = 'default' AND is_current = 1 ORDER BY version DESC LIMIT 1;"
    ).fetchone()
    if row is None:
        # Return default virtual v1 if none published yet
        return {
            "id": "rules_default_0",
            "version": 1,
            "title": "House Rules",
            "body_markdown": "No house rules published yet.",
            "is_current": True,
            "created_at": _utc_now_iso(),
            "acknowledgements": [],
        }
    return _row_to_rules_doc(conn, row)


def publish_house_rules(
    conn: sqlite3.Connection,
    *,
    title: str,
    body_markdown: str,
    actor_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    rule_id = f"rules_{uuid.uuid4().hex[:16]}"
    with begin_immediate(conn):
        ver_row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 AS next_ver FROM house_rules WHERE house_id = 'default';"
        ).fetchone()
        next_ver = int(ver_row["next_ver"]) if ver_row else 1
        conn.execute(
            "UPDATE house_rules SET is_current = 0 WHERE house_id = 'default' AND is_current = 1;"
        )
        conn.execute(
            """
            INSERT INTO house_rules (
                id, house_id, version, title, body_markdown, is_current,
                created_by_resident_id, created_at
            ) VALUES (?, 'default', ?, ?, ?, 1, ?, ?);
            """,
            (rule_id, next_ver, title, body_markdown, actor_resident_id, now_iso),
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=actor_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="house_rules.published",
            entity_type="house_rules",
            entity_id=rule_id,
            diff={"version": next_ver, "title": title},
        )
        row = conn.execute("SELECT * FROM house_rules WHERE id = ?;", (rule_id,)).fetchone()
        assert row is not None
        return _row_to_rules_doc(conn, row)


def acknowledge_house_rules(
    conn: sqlite3.Connection,
    *,
    resident_id: str,
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        row = conn.execute(
            "SELECT * FROM house_rules WHERE house_id = 'default' AND is_current = 1 ORDER BY version DESC LIMIT 1;"
        ).fetchone()
        if row is None:
            raise GovernanceError(404, "house_rules_not_found", "No house rules document published")
        conn.execute(
            """
            INSERT OR IGNORE INTO house_rule_acknowledgements (
                house_rule_id, resident_id, acknowledged_at
            ) VALUES (?, ?, ?);
            """,
            (str(row["id"]), resident_id, now_iso),
        )
        return _row_to_rules_doc(conn, row)


def list_house_rules_history(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM house_rules WHERE house_id = 'default' ORDER BY version DESC;"
    ).fetchall()
    return [_row_to_rules_doc(conn, r) for r in rows]


# -----------------------------------------------------------------------------
# Announcements
# -----------------------------------------------------------------------------
def _row_to_announcement(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "body_markdown": str(row["body_markdown"]),
        "is_pinned": bool(int(row["is_pinned"])),
        "show_on_kiosk": bool(int(row["show_on_kiosk"])),
        "author_display_name": str(row["author_display_name"]),
        "expires_at": row["expires_at"],
        "created_at": str(row["created_at"]),
    }


def list_announcements(
    conn: sqlite3.Connection,
    *,
    kiosk_only: bool = False,
) -> list[dict[str, Any]]:
    now_iso = _utc_now_iso()
    extra = "AND a.show_on_kiosk = 1" if kiosk_only else ""
    rows = conn.execute(
        f"""
        SELECT a.*, r.display_name AS author_display_name
        FROM announcements a
        JOIN residents r ON r.id = a.author_resident_id
        WHERE a.house_id = 'default'
          AND (a.expires_at IS NULL OR a.expires_at > ?)
          {extra}
        ORDER BY a.is_pinned DESC, a.created_at DESC;
        """,
        (now_iso,),
    ).fetchall()
    return [_row_to_announcement(r) for r in rows]


def create_announcement(
    conn: sqlite3.Connection,
    *,
    title: str,
    body_markdown: str,
    is_pinned: bool,
    show_on_kiosk: bool,
    expires_at: str | None,
    author_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    ann_id = f"ann_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO announcements (
                id, house_id, author_resident_id, title, body_markdown,
                is_pinned, show_on_kiosk, expires_at, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                ann_id,
                author_resident_id,
                title,
                body_markdown,
                1 if is_pinned else 0,
                1 if show_on_kiosk else 0,
                expires_at,
                now_iso,
                now_iso,
            ),
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=author_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="announcement.created",
            entity_type="announcement",
            entity_id=ann_id,
            diff={"title": title, "is_pinned": is_pinned},
        )
        row = conn.execute(
            """
            SELECT a.*, r.display_name AS author_display_name
            FROM announcements a
            JOIN residents r ON r.id = a.author_resident_id
            WHERE a.id = ?;
            """,
            (ann_id,),
        ).fetchone()
        assert row is not None
        return _row_to_announcement(row)


def delete_announcement(
    conn: sqlite3.Connection,
    *,
    announcement_id: str,
    caller_resident_id: str,
    caller_role: str,
) -> None:
    with begin_immediate(conn):
        row = conn.execute(
            "SELECT author_resident_id FROM announcements WHERE id = ?;", (announcement_id,)
        ).fetchone()
        if row is None:
            raise GovernanceError(404, "announcement_not_found", "Announcement not found")
        if caller_role != "admin" and str(row["author_resident_id"]) != caller_resident_id:
            raise GovernanceError(403, "forbidden", "Only admin or author may delete announcement")
        conn.execute("DELETE FROM announcements WHERE id = ?;", (announcement_id,))


# -----------------------------------------------------------------------------
# Polls & Voting (Named & Anonymous Ballot Separation)
# -----------------------------------------------------------------------------
def _eligible_voter_count(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM residents WHERE house_id = 'default' AND is_active = 1 AND role IN ('admin', 'member');"
    ).fetchone()
    return int(row["cnt"]) if row else 0


def _build_poll_dto(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    caller_resident_id: str | None = None,
) -> dict[str, Any]:
    poll_id = str(row["id"])
    raw_options = json.loads(str(row["options_json"] or "[]"))
    # Normalize options to list of {"option_id", "label"}
    options_norm: list[dict[str, str]] = []
    for idx, opt in enumerate(raw_options):
        if isinstance(opt, dict):
            options_norm.append(
                {
                    "option_id": str(opt.get("option_id") or f"opt_{idx + 1}"),
                    "label": str(opt.get("label") or opt.get("option_id") or ""),
                }
            )
        else:
            options_norm.append({"option_id": f"opt_{idx + 1}", "label": str(opt)})

    part_row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM poll_participations WHERE poll_id = ?;",
        (poll_id,),
    ).fetchone()
    participation_count = int(part_row["cnt"]) if part_row else 0

    has_voted = False
    if caller_resident_id is not None:
        hv = conn.execute(
            "SELECT 1 FROM poll_participations WHERE poll_id = ? AND resident_id = ?;",
            (poll_id, caller_resident_id),
        ).fetchone()
        has_voted = hv is not None

    eligible = _eligible_voter_count(conn)
    quorum_bps = int(row["quorum_bps"])
    quorum_met = eligible > 0 and (participation_count * 10000) >= (eligible * quorum_bps)

    vote_rows = conn.execute(
        "SELECT option_id, COUNT(*) AS cnt FROM poll_votes WHERE poll_id = ? GROUP BY option_id;",
        (poll_id,),
    ).fetchall()
    counts = {str(vr["option_id"]): int(vr["cnt"]) for vr in vote_rows}

    options_out: list[dict[str, Any]] = [
        {
            "option_id": o["option_id"],
            "label": o["label"],
            "vote_count": counts.get(o["option_id"], 0),
        }
        for o in options_norm
    ]

    winning_option_id: str | None = None
    if str(row["status"]) == "CLOSED" and quorum_met and options_out:
        max_votes = max(int(o["vote_count"]) for o in options_out)
        if max_votes > 0:
            leaders = [
                str(o["option_id"]) for o in options_out if int(o["vote_count"]) == max_votes
            ]
            if len(leaders) == 1:
                winning_option_id = leaders[0]

    return {
        "id": poll_id,
        "title": str(row["title"]),
        "description": row["description"],
        "ballot_type": str(row["ballot_type"]),
        "quorum_bps": quorum_bps,
        "tie_break_rule": str(row["tie_break_rule"]),
        "status": str(row["status"]),
        "closes_at": str(row["closes_at"]),
        "participation_count": participation_count,
        "has_voted": has_voted,
        "quorum_met": quorum_met,
        "winning_option_id": winning_option_id,
        "options": options_out,
    }


def list_polls(conn: sqlite3.Connection, *, caller_resident_id: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM polls ORDER BY created_at DESC, id ASC;").fetchall()
    return [_build_poll_dto(conn, r, caller_resident_id=caller_resident_id) for r in rows]


def create_poll(
    conn: sqlite3.Connection,
    *,
    title: str,
    description: str | None,
    ballot_type: str,
    options: list[str],
    quorum_bps: int,
    tie_break_rule: str,
    closes_at: str,
    created_by_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    if len(options) < 2:
        raise GovernanceError(400, "invalid_poll_options", "Poll must have at least 2 options")
    poll_id = f"poll_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    options_norm = [
        {"option_id": f"opt_{idx + 1}", "label": opt_label} for idx, opt_label in enumerate(options)
    ]
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO polls (
                id, house_id, created_by_resident_id, title, description,
                ballot_type, options_json, quorum_bps, tie_break_rule,
                status, closes_at, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?);
            """,
            (
                poll_id,
                created_by_resident_id,
                title,
                description,
                ballot_type,
                json.dumps(options_norm),
                quorum_bps,
                tie_break_rule,
                closes_at,
                now_iso,
                now_iso,
            ),
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=created_by_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="poll.created",
            entity_type="poll",
            entity_id=poll_id,
            diff={"title": title, "ballot_type": ballot_type, "quorum_bps": quorum_bps},
        )
        row = conn.execute("SELECT * FROM polls WHERE id = ?;", (poll_id,)).fetchone()
        assert row is not None
        return _build_poll_dto(conn, row, caller_resident_id=created_by_resident_id)


def cast_poll_vote(
    conn: sqlite3.Connection,
    *,
    poll_id: str,
    option_id: str,
    resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    with begin_immediate(conn):
        row = conn.execute("SELECT * FROM polls WHERE id = ?;", (poll_id,)).fetchone()
        if row is None:
            raise GovernanceError(404, "poll_not_found", f"Poll {poll_id!r} not found")
        if str(row["status"]) != "OPEN":
            raise GovernanceError(409, "poll_closed", "Poll is no longer open")
        if now >= _parse_utc(str(row["closes_at"])):
            raise GovernanceError(409, "poll_expired", "Poll deadline has passed")

        raw_options = json.loads(str(row["options_json"] or "[]"))
        valid_ids = {
            str(o.get("option_id") if isinstance(o, dict) else f"opt_{idx + 1}")
            for idx, o in enumerate(raw_options)
        }
        if option_id not in valid_ids:
            raise GovernanceError(400, "invalid_option", f"Unknown poll option {option_id!r}")

        existing = conn.execute(
            "SELECT 1 FROM poll_participations WHERE poll_id = ? AND resident_id = ?;",
            (poll_id, resident_id),
        ).fetchone()
        if existing is not None:
            raise GovernanceError(409, "already_voted", "Resident has already voted in this poll")

        conn.execute(
            "INSERT INTO poll_participations (poll_id, resident_id, voted_at) VALUES (?, ?, ?);",
            (poll_id, resident_id, now_iso),
        )
        ballot_resident_id = None if str(row["ballot_type"]) == "anonymous_ballot" else resident_id
        conn.execute(
            """
            INSERT INTO poll_votes (id, poll_id, resident_id, option_id, cast_at)
            VALUES (?, ?, ?, ?, ?);
            """,
            (f"vote_{uuid.uuid4().hex[:16]}", poll_id, ballot_resident_id, option_id, now_iso),
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="poll.voted",
            entity_type="poll",
            entity_id=poll_id,
            diff={
                "ballot_type": str(row["ballot_type"]),
                "option_id": option_id if str(row["ballot_type"]) == "named" else "[ANON_BALLOT]",
            },
        )
        updated = conn.execute("SELECT * FROM polls WHERE id = ?;", (poll_id,)).fetchone()
        assert updated is not None
        return _build_poll_dto(conn, updated, caller_resident_id=resident_id)


def close_poll(
    conn: sqlite3.Connection,
    *,
    poll_id: str,
    caller_resident_id: str,
    caller_role: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        row = conn.execute("SELECT * FROM polls WHERE id = ?;", (poll_id,)).fetchone()
        if row is None:
            raise GovernanceError(404, "poll_not_found", f"Poll {poll_id!r} not found")
        if caller_role != "admin" and str(row["created_by_resident_id"]) != caller_resident_id:
            raise GovernanceError(403, "forbidden", "Only admin or poll creator may close poll")
        if str(row["status"]) != "OPEN":
            raise GovernanceError(409, "poll_already_closed", "Poll is already closed")

        part_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM poll_participations WHERE poll_id = ?;",
            (poll_id,),
        ).fetchone()
        participation_count = int(part_row["cnt"]) if part_row else 0
        eligible = _eligible_voter_count(conn)
        quorum_met = eligible > 0 and (participation_count * 10000) >= (
            eligible * int(row["quorum_bps"])
        )
        new_status = "CLOSED" if quorum_met else "QUORUM_NOT_MET"
        conn.execute(
            "UPDATE polls SET status = ?, updated_at = ? WHERE id = ?;",
            (new_status, now_iso, poll_id),
        )
        updated = conn.execute("SELECT * FROM polls WHERE id = ?;", (poll_id,)).fetchone()
        assert updated is not None
        dto = _build_poll_dto(conn, updated, caller_resident_id=caller_resident_id)
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=caller_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="poll.closed",
            entity_type="poll",
            entity_id=poll_id,
            diff={
                "status": new_status,
                "quorum_met": dto["quorum_met"],
                "winning_option_id": dto["winning_option_id"],
            },
        )
        return dto


# -----------------------------------------------------------------------------
# Condition Reports & Inspection Checklists
# -----------------------------------------------------------------------------
def list_condition_reports(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM condition_reports ORDER BY observed_at DESC, created_at DESC;"
    ).fetchall()
    return [
        {
            "id": str(r["id"]),
            "report_type": str(r["report_type"]),
            "room_id": r["room_id"],
            "area_label": str(r["area_label"]),
            "condition_status": str(r["condition_status"]),
            "notes": r["notes"],
            "photo_attachment_id": r["photo_attachment_id"],
            "reported_by_resident_id": str(r["reported_by_resident_id"]),
            "observed_at": str(r["observed_at"]),
        }
        for r in rows
    ]


def create_condition_report(
    conn: sqlite3.Connection,
    *,
    report_type: str,
    room_id: str | None,
    area_label: str,
    condition_status: str,
    notes: str | None,
    photo_attachment_id: str | None,
    observed_at: str | None,
    reported_by_resident_id: str,
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    obs = observed_at or now_iso
    rep_id = f"cond_{uuid.uuid4().hex[:16]}"
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO condition_reports (
                id, house_id, report_type, room_id, area_label, condition_status,
                notes, photo_attachment_id, reported_by_resident_id, observed_at, created_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                rep_id,
                report_type,
                room_id,
                area_label,
                condition_status,
                notes,
                photo_attachment_id,
                reported_by_resident_id,
                obs,
                now_iso,
            ),
        )
    return {
        "id": rep_id,
        "report_type": report_type,
        "room_id": room_id,
        "area_label": area_label,
        "condition_status": condition_status,
        "notes": notes,
        "photo_attachment_id": photo_attachment_id,
        "reported_by_resident_id": reported_by_resident_id,
        "observed_at": obs,
    }


def _build_checklist_dto(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    items = conn.execute(
        "SELECT * FROM inspection_checklist_items WHERE checklist_id = ? ORDER BY rowid ASC;",
        (str(row["id"]),),
    ).fetchall()
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "scheduled_at": row["scheduled_at"],
        "calendar_event_id": row["calendar_event_id"],
        "status": str(row["status"]),
        "items": [
            {
                "id": str(it["id"]),
                "area_name": str(it["area_name"]),
                "task_description": str(it["task_description"]),
                "effort_points": int(it["effort_points"]),
                "claimed_by_resident_id": it["claimed_by_resident_id"],
                "is_done": bool(int(it["is_done"])),
                "completed_at": it["completed_at"],
                "photo_attachment_id": it["photo_attachment_id"],
            }
            for it in items
        ],
    }


def list_inspection_checklists(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM inspection_checklists ORDER BY created_at DESC;").fetchall()
    return [_build_checklist_dto(conn, r) for r in rows]


def create_inspection_checklist(
    conn: sqlite3.Connection,
    *,
    title: str,
    scheduled_at: str | None,
    calendar_event_id: str | None,
    items: list[dict[str, Any]],
    created_by_resident_id: str,
) -> dict[str, Any]:
    chk_id = f"chk_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO inspection_checklists (
                id, house_id, title, scheduled_at, calendar_event_id, status,
                created_by_resident_id, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, 'OPEN', ?, ?, ?);
            """,
            (
                chk_id,
                title,
                scheduled_at,
                calendar_event_id,
                created_by_resident_id,
                now_iso,
                now_iso,
            ),
        )
        for it in items:
            conn.execute(
                """
                INSERT INTO inspection_checklist_items (
                    id, checklist_id, area_name, task_description, effort_points, is_done
                ) VALUES (?, ?, ?, ?, ?, 0);
                """,
                (
                    f"chki_{uuid.uuid4().hex[:16]}",
                    chk_id,
                    str(it["area_name"]),
                    str(it["task_description"]),
                    int(it.get("effort_points", 2)),
                ),
            )
        row = conn.execute(
            "SELECT * FROM inspection_checklists WHERE id = ?;", (chk_id,)
        ).fetchone()
        assert row is not None
        return _build_checklist_dto(conn, row)


def toggle_inspection_checklist_item(
    conn: sqlite3.Connection,
    *,
    checklist_id: str,
    item_id: str,
    resident_id: str,
    is_done: bool | None = None,
    claim: bool | None = None,
    photo_attachment_id: str | None = None,
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        chk = conn.execute(
            "SELECT * FROM inspection_checklists WHERE id = ?;", (checklist_id,)
        ).fetchone()
        if chk is None:
            raise GovernanceError(404, "checklist_not_found", "Checklist not found")
        item = conn.execute(
            "SELECT * FROM inspection_checklist_items WHERE id = ? AND checklist_id = ?;",
            (item_id, checklist_id),
        ).fetchone()
        if item is None:
            raise GovernanceError(404, "checklist_item_not_found", "Checklist item not found")

        new_done = int(is_done) if is_done is not None else int(item["is_done"])
        completed_at = (
            now_iso
            if new_done == 1 and item["completed_at"] is None
            else (None if new_done == 0 else item["completed_at"])
        )
        claimed_by = (
            resident_id
            if (claim is True or (new_done == 1 and item["claimed_by_resident_id"] is None))
            else (None if claim is False else item["claimed_by_resident_id"])
        )
        photo_id = (
            photo_attachment_id if photo_attachment_id is not None else item["photo_attachment_id"]
        )
        conn.execute(
            """
            UPDATE inspection_checklist_items
               SET is_done = ?, completed_at = ?, claimed_by_resident_id = ?, photo_attachment_id = ?
             WHERE id = ?;
            """,
            (new_done, completed_at, claimed_by, photo_id, item_id),
        )

        # Recompute parent checklist status
        all_items = conn.execute(
            "SELECT is_done, claimed_by_resident_id FROM inspection_checklist_items WHERE checklist_id = ?;",
            (checklist_id,),
        ).fetchall()
        done_count = sum(int(x["is_done"]) for x in all_items)
        if all_items and done_count == len(all_items):
            parent_status = "COMPLETED"
        elif done_count > 0 or any(x["claimed_by_resident_id"] is not None for x in all_items):
            parent_status = "IN_PROGRESS"
        else:
            parent_status = "OPEN"

        conn.execute(
            "UPDATE inspection_checklists SET status = ?, updated_at = ? WHERE id = ?;",
            (parent_status, now_iso, checklist_id),
        )
        updated_chk = conn.execute(
            "SELECT * FROM inspection_checklists WHERE id = ?;", (checklist_id,)
        ).fetchone()
        assert updated_chk is not None
        return _build_checklist_dto(conn, updated_chk)
