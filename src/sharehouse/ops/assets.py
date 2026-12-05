"""Household asset, personal borrowing boundary, warranty & service log vault."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sharehouse.db.engine import begin_immediate


class AssetError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_service_log(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "asset_id": str(row["asset_id"]),
        "performed_by_resident_id": row["performed_by_resident_id"],
        "service_date": str(row["service_date"]),
        "summary": str(row["summary"]),
        "cost_cents": row["cost_cents"],
        "linked_bill_id": row["linked_bill_id"],
        "created_at": str(row["created_at"]),
    }


def _row_to_asset(
    conn: sqlite3.Connection, row: sqlite3.Row, *, include_logs: bool = False
) -> dict[str, Any]:
    logs: list[dict[str, Any]] = []
    if include_logs:
        log_rows = conn.execute(
            "SELECT * FROM asset_service_logs WHERE asset_id = ? ORDER BY service_date DESC, created_at DESC;",
            (str(row["id"]),),
        ).fetchall()
        logs = [_row_to_service_log(lr) for lr in log_rows]
    data: dict[str, Any] = {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "category": str(row["category"]),
        "ownership_scope": str(row["ownership_scope"]),
        "owner_resident_id": row["owner_resident_id"],
        "borrowing_policy": str(row["borrowing_policy"]),
        "location": row["location"],
        "serial_number": row["serial_number"],
        "purchase_date": row["purchase_date"],
        "purchase_cost_cents": row["purchase_cost_cents"],
        "currency": str(row["currency"]),
        "warranty_expires_at": row["warranty_expires_at"],
        "receipt_attachment_id": row["receipt_attachment_id"],
        "manual_attachment_id": row["manual_attachment_id"],
        "service_interval_days": row["service_interval_days"],
        "next_service_due_at": row["next_service_due_at"],
        "shutoff_notes": row["shutoff_notes"],
        "buyout_rule": str(row["buyout_rule"]),
        "service_logs": logs,
    }
    return data


def list_assets(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM household_assets ORDER BY name ASC, id ASC;").fetchall()
    return [_row_to_asset(conn, r, include_logs=False) for r in rows]


def get_asset(conn: sqlite3.Connection, asset_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM household_assets WHERE id = ?;", (asset_id,)).fetchone()
    if row is None:
        raise AssetError(404, "asset_not_found", f"Asset {asset_id!r} not found")
    return _row_to_asset(conn, row, include_logs=True)


def create_asset(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
    scope = str(data["ownership_scope"])
    owner_id = data.get("owner_resident_id")
    if scope in {"PERSONAL_BORROWABLE", "PERSONAL_DO_NOT_USE"} and not owner_id:
        raise AssetError(
            400,
            "owner_required",
            "owner_resident_id is required for PERSONAL_BORROWABLE / PERSONAL_DO_NOT_USE assets",
        )
    asset_id = f"asset_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    hs = conn.execute(
        "SELECT default_currency FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    currency = str(data.get("currency") or (hs["default_currency"] if hs else "AUD"))

    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO household_assets (
                id, house_id, name, category, ownership_scope, owner_resident_id,
                borrowing_policy, location, serial_number, purchase_date,
                purchase_cost_cents, currency, warranty_expires_at,
                receipt_attachment_id, manual_attachment_id,
                service_interval_days, next_service_due_at, shutoff_notes,
                buyout_rule, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                asset_id,
                data["name"],
                data["category"],
                scope,
                owner_id,
                data.get("borrowing_policy", "ask_first"),
                data.get("location"),
                data.get("serial_number"),
                data.get("purchase_date"),
                data.get("purchase_cost_cents"),
                currency,
                data.get("warranty_expires_at"),
                data.get("receipt_attachment_id"),
                data.get("manual_attachment_id"),
                data.get("service_interval_days"),
                data.get("next_service_due_at"),
                data.get("shutoff_notes"),
                data.get("buyout_rule", "none"),
                now_iso,
                now_iso,
            ),
        )
        row = conn.execute("SELECT * FROM household_assets WHERE id = ?;", (asset_id,)).fetchone()
        assert row is not None
        return _row_to_asset(conn, row, include_logs=True)


def update_asset(conn: sqlite3.Connection, asset_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    with begin_immediate(conn):
        existing = conn.execute(
            "SELECT * FROM household_assets WHERE id = ?;", (asset_id,)
        ).fetchone()
        if existing is None:
            raise AssetError(404, "asset_not_found", f"Asset {asset_id!r} not found")
        allowed = {
            "name",
            "ownership_scope",
            "borrowing_policy",
            "location",
            "warranty_expires_at",
            "service_interval_days",
            "next_service_due_at",
            "shutoff_notes",
            "buyout_rule",
        }
        updates: list[str] = []
        params: list[Any] = []
        for k, v in patch.items():
            if k in allowed:
                updates.append(f"{k} = ?")
                params.append(v)
        if updates:
            updates.append("updated_at = ?")
            params.append(_utc_now_iso())
            params.append(asset_id)
            conn.execute(
                f"UPDATE household_assets SET {', '.join(updates)} WHERE id = ?;",
                tuple(params),
            )
        updated = conn.execute(
            "SELECT * FROM household_assets WHERE id = ?;", (asset_id,)
        ).fetchone()
        assert updated is not None
        return _row_to_asset(conn, updated, include_logs=True)


def delete_asset(conn: sqlite3.Connection, asset_id: str) -> None:
    with begin_immediate(conn):
        cur = conn.execute("DELETE FROM household_assets WHERE id = ?;", (asset_id,))
        if cur.rowcount == 0:
            raise AssetError(404, "asset_not_found", f"Asset {asset_id!r} not found")


def list_service_logs(conn: sqlite3.Connection, asset_id: str) -> list[dict[str, Any]]:
    exists = conn.execute("SELECT 1 FROM household_assets WHERE id = ?;", (asset_id,)).fetchone()
    if exists is None:
        raise AssetError(404, "asset_not_found", f"Asset {asset_id!r} not found")
    rows = conn.execute(
        "SELECT * FROM asset_service_logs WHERE asset_id = ? ORDER BY service_date DESC, created_at DESC;",
        (asset_id,),
    ).fetchall()
    return [_row_to_service_log(r) for r in rows]


def add_service_log(
    conn: sqlite3.Connection,
    *,
    asset_id: str,
    service_date: str,
    summary: str,
    cost_cents: int | None,
    linked_bill_id: str | None,
    performed_by_resident_id: str,
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    log_id = f"aslog_{uuid.uuid4().hex[:16]}"
    with begin_immediate(conn):
        asset = conn.execute(
            "SELECT id, service_interval_days FROM household_assets WHERE id = ?;",
            (asset_id,),
        ).fetchone()
        if asset is None:
            raise AssetError(404, "asset_not_found", f"Asset {asset_id!r} not found")

        conn.execute(
            """
            INSERT INTO asset_service_logs (
                id, asset_id, performed_by_resident_id, service_date,
                summary, cost_cents, linked_bill_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                log_id,
                asset_id,
                performed_by_resident_id,
                service_date,
                summary,
                cost_cents,
                linked_bill_id,
                now_iso,
            ),
        )
        if asset["service_interval_days"] is not None:
            next_due = (
                date.fromisoformat(service_date)
                + timedelta(days=int(asset["service_interval_days"]))
            ).isoformat()
            conn.execute(
                "UPDATE household_assets SET next_service_due_at = ?, updated_at = ? WHERE id = ?;",
                (next_due, now_iso, asset_id),
            )
        row = conn.execute("SELECT * FROM asset_service_logs WHERE id = ?;", (log_id,)).fetchone()
        assert row is not None
        return _row_to_service_log(row)
