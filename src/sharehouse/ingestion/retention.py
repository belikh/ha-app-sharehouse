"""Daily /data/attachments TTL purge job (0d / 90d / 1y / 7y retention)."""

from __future__ import annotations

import contextlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sharehouse.db.engine import begin_immediate
from sharehouse.schemas.common import RetentionWindow
from sharehouse.security.audit import AuditLogger
from sharehouse.security.vault import VaultLockedError

_RETENTION_DAYS: dict[str, int] = {
    "0d": 0,
    "90d": 90,
    "1y": 365,
    "7y": 2555,
}


def compute_retention_expires_at(
    retention: RetentionWindow | str,
    *,
    now_utc: datetime | None = None,
) -> str:
    now = now_utc or datetime.now(UTC)
    days = _RETENTION_DAYS.get(str(retention), 90)
    return (now + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def purge_expired_attachments(
    conn: sqlite3.Connection,
    attachments_dir: Path,
    *,
    audit: AuditLogger | None = None,
    now_utc: datetime | None = None,
) -> int:
    """Delete expired raw attachment files on disk and stamp purged_at + AuditEvent."""
    now = now_utc or datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        """
        SELECT id, storage_rel_path, content_sha256, retention_expires_at
        FROM bill_attachments
        WHERE purged_at IS NULL
          AND storage_rel_path IS NOT NULL
          AND retention_expires_at IS NOT NULL
          AND retention_expires_at <= ?;
        """,
        (now_iso,),
    ).fetchall()

    if not rows:
        return 0

    root = attachments_dir.resolve()
    purged_ids: list[tuple[str, str, str]] = []

    for row in rows:
        att_id = str(row["id"])
        rel_path = str(row["storage_rel_path"])
        target = (root / rel_path).resolve()
        if target.is_relative_to(root) and target.is_file():
            target.unlink()
        purged_ids.append((att_id, rel_path, str(row["content_sha256"])))

    with begin_immediate(conn):
        for att_id, rel_path, sha in purged_ids:
            conn.execute(
                """
                UPDATE bill_attachments
                   SET purged_at = ?,
                       storage_rel_path = NULL
                 WHERE id = ?;
                """,
                (now_iso, att_id),
            )
            if audit is not None:
                with contextlib.suppress(VaultLockedError):
                    audit.log_event(
                        conn,
                        actor_ha_user_id=None,
                        actor_resident_id=None,
                        actor_display_name="retention_purge",
                        auth_channel="system_scheduler",
                        action="attachment.purged",
                        entity_type="bill_attachment",
                        entity_id=att_id,
                        diff={"storage_rel_path": rel_path, "content_sha256": sha},
                        in_existing_transaction=True,
                    )

    return len(purged_ids)
