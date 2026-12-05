"""Tamper-evident canonical-JSON HMAC-SHA256 audit logger & verifier."""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from sharehouse.db.engine import begin_immediate
from sharehouse.schemas.common import (
    AuditAuthChannel,
    AuditEventDTO,
    AuditEventListResponse,
    AuditVerifyResponse,
    RbacRole,
)
from sharehouse.security.vault import SecretVault

GENESIS_PREV_HASH = "0" * 64

_MEMBER_REDACTED_KEYS = frozenset(
    {
        "ip",
        "client_ip",
        "peer_ip",
        "source_ip",
        "remote_addr",
        "quarantine_metadata",
        "raw_text",
        "running_balance_cents",
        "source_metadata",
    }
)


def compute_audit_event_hash(
    signing_key: bytes,
    *,
    prev_hash: str,
    timestamp_utc: str,
    actor_ha_user_id: str | None,
    actor_resident_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    action: str,
    entity_type: str,
    entity_id: str,
    diff_json: str,
) -> str:
    canonical = json.dumps(
        [
            prev_hash,
            timestamp_utc,
            actor_ha_user_id,
            actor_resident_id,
            actor_display_name,
            auth_channel,
            action,
            entity_type,
            entity_id,
            diff_json,
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hmac.new(signing_key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def _redact_diff_json(raw_diff: str) -> str:
    try:
        parsed = json.loads(raw_diff)
    except ValueError:
        return "{}"

    def _scrub(node: Any) -> Any:
        if isinstance(node, dict):
            cleaned: dict[str, Any] = {}
            for k, v in node.items():
                if str(k).lower() in _MEMBER_REDACTED_KEYS:
                    cleaned[k] = "[REDACTED]"
                else:
                    cleaned[k] = _scrub(v)
            return cleaned
        if isinstance(node, list):
            return [_scrub(x) for x in node]
        return node

    return json.dumps(_scrub(parsed), separators=(",", ":"), ensure_ascii=False)


class AuditLogger:
    """Append-only HMAC-SHA256 hash-chained audit_events writer & chain verifier."""

    def __init__(self, vault: SecretVault) -> None:
        self.vault = vault

    def log_event(
        self,
        conn: sqlite3.Connection,
        *,
        actor_ha_user_id: str | None,
        actor_resident_id: str | None,
        actor_display_name: str,
        auth_channel: AuditAuthChannel,
        action: str,
        entity_type: str,
        entity_id: str,
        diff: dict[str, Any] | str | None = None,
        timestamp_utc: str | None = None,
        in_existing_transaction: bool = False,
    ) -> AuditEventDTO:
        ts = timestamp_utc or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        if diff is None:
            diff_json = "{}"
        elif isinstance(diff, str):
            diff_json = diff
        else:
            diff_json = json.dumps(diff, separators=(",", ":"), ensure_ascii=False)

        signing_key = self.vault.get_audit_signing_key()

        def _insert() -> AuditEventDTO:
            last = conn.execute(
                "SELECT event_hash FROM audit_events ORDER BY id DESC LIMIT 1;"
            ).fetchone()
            prev_hash = str(last["event_hash"]) if last is not None else GENESIS_PREV_HASH
            event_hash = compute_audit_event_hash(
                signing_key,
                prev_hash=prev_hash,
                timestamp_utc=ts,
                actor_ha_user_id=actor_ha_user_id,
                actor_resident_id=actor_resident_id,
                actor_display_name=actor_display_name,
                auth_channel=auth_channel,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                diff_json=diff_json,
            )
            cur = conn.execute(
                """
                INSERT INTO audit_events (
                    timestamp_utc, actor_ha_user_id, actor_resident_id, actor_display_name,
                    auth_channel, action, entity_type, entity_id, diff_json,
                    prev_hash, event_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ts,
                    actor_ha_user_id,
                    actor_resident_id,
                    actor_display_name,
                    auth_channel,
                    action,
                    entity_type,
                    entity_id,
                    diff_json,
                    prev_hash,
                    event_hash,
                ),
            )
            row_id = int(cur.lastrowid or 0)
            return AuditEventDTO(
                id=row_id,
                timestamp_utc=ts,
                actor_ha_user_id=actor_ha_user_id,
                actor_resident_id=actor_resident_id,
                actor_display_name=actor_display_name,
                auth_channel=auth_channel,
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                diff_json=diff_json,
                prev_hash=prev_hash,
                event_hash=event_hash,
            )

        if in_existing_transaction:
            return _insert()
        with begin_immediate(conn):
            return _insert()

    def verify_chain(self, conn: sqlite3.Connection) -> AuditVerifyResponse:
        signing_key = self.vault.get_audit_signing_key()
        rows = conn.execute(
            """
            SELECT id, timestamp_utc, actor_ha_user_id, actor_resident_id, actor_display_name,
                   auth_channel, action, entity_type, entity_id, diff_json, prev_hash, event_hash
            FROM audit_events
            ORDER BY id ASC;
            """
        ).fetchall()

        expected_prev = GENESIS_PREV_HASH
        checked = 0
        for row in rows:
            checked += 1
            row_id = int(row["id"])
            if not hmac.compare_digest(str(row["prev_hash"]), expected_prev):
                return AuditVerifyResponse(
                    valid=False,
                    checked_rows=checked,
                    head_hash=expected_prev,
                    first_broken_id=row_id,
                )
            expected_hash = compute_audit_event_hash(
                signing_key,
                prev_hash=str(row["prev_hash"]),
                timestamp_utc=str(row["timestamp_utc"]),
                actor_ha_user_id=row["actor_ha_user_id"],
                actor_resident_id=row["actor_resident_id"],
                actor_display_name=str(row["actor_display_name"]),
                auth_channel=str(row["auth_channel"]),
                action=str(row["action"]),
                entity_type=str(row["entity_type"]),
                entity_id=str(row["entity_id"]),
                diff_json=str(row["diff_json"]),
            )
            if not hmac.compare_digest(str(row["event_hash"]), expected_hash):
                return AuditVerifyResponse(
                    valid=False,
                    checked_rows=checked,
                    head_hash=expected_prev,
                    first_broken_id=row_id,
                )
            expected_prev = expected_hash

        return AuditVerifyResponse(
            valid=True,
            checked_rows=checked,
            head_hash=expected_prev,
            first_broken_id=None,
        )

    def list_events(
        self,
        conn: sqlite3.Connection,
        *,
        caller_role: RbacRole,
        caller_resident_id: str,
        entity_type: str | None = None,
        entity_id: str | None = None,
        action: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> AuditEventListResponse:
        if caller_role == "guest":
            raise PermissionError("Guests cannot access audit logs")

        clauses: list[str] = []
        params: list[Any] = []
        if entity_type is not None:
            clauses.append("entity_type = ?")
            params.append(entity_type)
        if entity_id is not None:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        if action is not None:
            clauses.append("action = ?")
            params.append(action)

        if caller_role == "member":
            # Exclude private quarantine admin-only actions
            clauses.append(
                "action NOT IN ('bank.tx_quarantine_viewed', 'bank.tx_dismissed_private')"
            )
        elif caller_role == "former_tenant":
            clauses.append(
                "(entity_type IN ('move_out_settlement', 'bill_split', 'payment_claim', 'resident') "
                "AND (actor_resident_id = ? OR entity_id = ?))"
            )
            params.extend([caller_resident_id, caller_resident_id])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total_row = conn.execute(
            f"SELECT COUNT(*) AS cnt FROM audit_events {where_sql};",
            tuple(params),
        ).fetchone()
        total = int(total_row["cnt"]) if total_row is not None else 0

        rows = conn.execute(
            f"""
            SELECT id, timestamp_utc, actor_ha_user_id, actor_resident_id, actor_display_name,
                   auth_channel, action, entity_type, entity_id, diff_json, prev_hash, event_hash
            FROM audit_events
            {where_sql}
            ORDER BY id DESC
            LIMIT ? OFFSET ?;
            """,
            (*params, limit, offset),
        ).fetchall()

        items: list[AuditEventDTO] = []
        for r in rows:
            diff_val = str(r["diff_json"])
            if caller_role in {"member", "former_tenant"}:
                diff_val = _redact_diff_json(diff_val)
            items.append(
                AuditEventDTO(
                    id=int(r["id"]),
                    timestamp_utc=str(r["timestamp_utc"]),
                    actor_ha_user_id=r["actor_ha_user_id"],
                    actor_resident_id=r["actor_resident_id"],
                    actor_display_name=str(r["actor_display_name"]),
                    auth_channel=r["auth_channel"],
                    action=str(r["action"]),
                    entity_type=str(r["entity_type"]),
                    entity_id=str(r["entity_id"]),
                    diff_json=diff_val,
                    prev_hash=str(r["prev_hash"]),
                    event_hash=str(r["event_hash"]),
                )
            )
        return AuditEventListResponse(total=total, items=items)
