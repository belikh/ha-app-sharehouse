"""4-role RBAC policy engine, guest expiry enforcement, and former_tenant scoping."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sharehouse.schemas.common import AuditAuthChannel, RbacRole

ListenerKind = Literal["ingress", "portal", "core"]


class RbacError(Exception):
    """Structured authorization error mapped to HTTP 401/403."""

    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


@dataclass(frozen=True)
class CallerIdentity:
    resident_id: str
    display_name: str
    role: RbacRole
    ha_user_id: str | None
    auth_channel: AuditAuthChannel
    is_active: bool
    expires_at: str | None = None
    csrf_token: str | None = None
    session_id: str | None = None
    token_scope: Literal["kiosk", "mobile_push", "core_integration"] | None = None
    listener: ListenerKind = "ingress"


def parse_utc_iso(value: str) -> datetime:
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def ensure_not_guest_expired(
    identity: CallerIdentity,
    now_utc: datetime | None = None,
) -> None:
    """Enforce mandatory expires_at check on guest role on every request."""
    if identity.role != "guest":
        return
    now = now_utc or datetime.now(UTC)
    if not identity.expires_at:
        raise RbacError(403, "guest_expired", "Guest account has no valid expiry timestamp")
    try:
        expiry = parse_utc_iso(identity.expires_at)
    except ValueError as exc:
        raise RbacError(403, "guest_expired", "Invalid guest expiry timestamp") from exc
    if now >= expiry:
        raise RbacError(403, "guest_expired", "Guest access has expired")


def require_roles(
    identity: CallerIdentity,
    allowed_roles: set[RbacRole] | frozenset[RbacRole],
    *,
    now_utc: datetime | None = None,
) -> CallerIdentity:
    """Verify caller is active, unexpired if guest, and holds one of allowed_roles."""
    if not identity.is_active:
        raise RbacError(403, "resident_inactive", "Resident account is inactive")
    ensure_not_guest_expired(identity, now_utc=now_utc)
    if identity.role not in allowed_roles:
        raise RbacError(
            403,
            "forbidden_role",
            f"Role '{identity.role}' is not permitted for this operation",
        )
    return identity


def get_former_tenant_occupancy_windows(
    conn: sqlite3.Connection,
    resident_id: str,
) -> list[tuple[str, str | None]]:
    """Return [(move_in_date, move_out_date)] windows for a former_tenant."""
    rows = conn.execute(
        """
        SELECT move_in_date, move_out_date
        FROM occupancies
        WHERE resident_id = ?
        ORDER BY move_in_date ASC;
        """,
        (resident_id,),
    ).fetchall()
    return [(str(r["move_in_date"]), r["move_out_date"]) for r in rows]


def date_range_overlaps_occupancy(
    windows: list[tuple[str, str | None]],
    period_start: str | None,
    period_end: str | None,
    fallback_date: str | None = None,
) -> bool:
    """Check whether a bill/ledger date range overlaps any resident occupancy window."""
    if not windows:
        return False
    start = period_start or fallback_date
    end = period_end or fallback_date or start
    if start is None or end is None:
        return False
    for move_in, move_out in windows:
        effective_out = move_out or "9999-12-31"
        if start <= effective_out and end >= move_in:
            return True
    return False


def maybe_auto_deactivate_former_tenant(
    conn: sqlite3.Connection,
    resident_id: str,
    net_balance_cents: int,
    *,
    now_utc: datetime | None = None,
) -> bool:
    """Deactivate former_tenant once net_balance_cents == 0 and grace_days elapsed."""
    if net_balance_cents != 0:
        return False
    row = conn.execute(
        """
        SELECT r.role, r.is_active, hs.former_tenant_grace_days
        FROM residents r
        JOIN house_settings hs ON hs.house_id = r.house_id
        WHERE r.id = ?;
        """,
        (resident_id,),
    ).fetchone()
    if row is None or row["role"] != "former_tenant" or int(row["is_active"]) == 0:
        return False

    grace_days = int(row["former_tenant_grace_days"])
    occ_row = conn.execute(
        "SELECT MAX(move_out_date) AS max_out FROM occupancies WHERE resident_id = ?;",
        (resident_id,),
    ).fetchone()
    if occ_row is None or occ_row["max_out"] is None:
        return False

    move_out_str = str(occ_row["max_out"])
    move_out_dt = datetime.strptime(move_out_str, "%Y-%m-%d").replace(tzinfo=UTC)
    now = now_utc or datetime.now(UTC)
    if now < move_out_dt + timedelta(days=grace_days):
        return False

    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "UPDATE residents SET is_active = 0, updated_at = ? WHERE id = ?;",
        (now_iso, resident_id),
    )
    conn.execute(
        "UPDATE external_sessions SET revoked_at = ? WHERE resident_id = ? AND revoked_at IS NULL;",
        (now_iso, resident_id),
    )
    return True
