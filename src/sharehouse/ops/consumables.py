"""Shared consumables, HA todo.* sync, Bought It auto-split, Kiosk queue & stock/barcode."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any

from sharehouse.contracts import ActionQueueProtocol, LedgerServiceProtocol
from sharehouse.db.engine import begin_immediate
from sharehouse.security.audit import AuditLogger
from sharehouse.security.vault import VaultLockedError


class ConsumableError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_consumable(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "category": row["category"],
        "quantity": row["quantity"],
        "unit": row["unit"],
        "brand_note": row["brand_note"],
        "urgency": str(row["urgency"]),
        "preferred_store": row["preferred_store"],
        "stock_qty": row["stock_qty"],
        "min_stock_qty": row["min_stock_qty"],
        "par_level_qty": row["par_level_qty"],
        "barcode_ean": row["barcode_ean"],
        "best_before_date": row["best_before_date"],
        "cost_mode": str(row["cost_mode"]),
        "funding_source": str(row["funding_source"]),
        "status": str(row["status"]),
        "ha_todo_item_uid": row["ha_todo_item_uid"],
        "nfc_tag_id": row["nfc_tag_id"],
        "last_bought_by_resident_id": row["last_bought_by_resident_id"],
        "next_turn_resident_id": row["next_turn_resident_id"],
    }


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


def _advance_buyer_turn(conn: sqlite3.Connection, bought_by_resident_id: str) -> str | None:
    rows = conn.execute(
        """
        SELECT id FROM residents
        WHERE house_id = 'default' AND is_active = 1 AND role IN ('admin', 'member')
        ORDER BY created_at ASC, id ASC;
        """
    ).fetchall()
    ring = [str(r["id"]) for r in rows]
    if not ring:
        return None
    if bought_by_resident_id not in ring:
        return ring[0]
    idx = ring.index(bought_by_resident_id)
    return ring[(idx + 1) % len(ring)]


def list_consumables(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM consumables WHERE status != 'ARCHIVED' ORDER BY created_at DESC, id ASC;"
    ).fetchall()
    return [_row_to_consumable(r) for r in rows]


async def create_consumable(
    conn: sqlite3.Connection,
    *,
    name: str,
    category: str | None = None,
    quantity: float | None = None,
    unit: str | None = None,
    brand_note: str | None = None,
    urgency: str = "normal",
    preferred_store: str | None = None,
    nfc_tag_id: str | None = None,
    stock_qty: float | None = None,
    min_stock_qty: float | None = None,
    par_level_qty: float | None = None,
    barcode_ean: str | None = None,
    best_before_date: str | None = None,
    cost_mode: str = "bought_it_auto_split",
    funding_source: str = "equal_split",
    sync_ha_todo: bool = True,
    added_by_resident_id: str | None = None,
    core_client: Any = None,
) -> dict[str, Any]:
    if min_stock_qty is not None and par_level_qty is not None and par_level_qty < min_stock_qty:
        raise ConsumableError(400, "invalid_par_level", "par_level_qty must be >= min_stock_qty")

    item_id = f"cons_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    todo_uid: str | None = None
    ha_todo_entity_id: str | None = None

    with begin_immediate(conn):
        if nfc_tag_id:
            dup = conn.execute(
                "SELECT id FROM consumables WHERE nfc_tag_id = ?;", (nfc_tag_id,)
            ).fetchone()
            if dup is not None:
                raise ConsumableError(409, "duplicate_nfc_tag", "NFC tag already assigned")
        hs = conn.execute(
            "SELECT ha_todo_entity_id FROM house_settings WHERE house_id = 'default';"
        ).fetchone()
        if hs and hs["ha_todo_entity_id"]:
            ha_todo_entity_id = str(hs["ha_todo_entity_id"])

        added_by_fk = added_by_resident_id
        if added_by_fk:
            exists = conn.execute(
                "SELECT 1 FROM residents WHERE id = ?;", (added_by_fk,)
            ).fetchone()
            if exists is None:
                added_by_fk = None

        next_turn = _advance_buyer_turn(conn, added_by_fk or "")
        conn.execute(
            """
            INSERT INTO consumables (
                id, house_id, name, category, quantity, unit, brand_note, urgency,
                preferred_store, stock_qty, min_stock_qty, par_level_qty,
                barcode_ean, best_before_date, cost_mode, funding_source, status,
                ha_todo_item_uid, nfc_tag_id, next_turn_resident_id,
                added_by_resident_id, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEEDED', ?, ?, ?, ?, ?, ?);
            """,
            (
                item_id,
                name,
                category,
                quantity,
                unit,
                brand_note,
                urgency,
                preferred_store,
                stock_qty,
                min_stock_qty,
                par_level_qty,
                barcode_ean,
                best_before_date,
                cost_mode,
                funding_source,
                todo_uid,
                nfc_tag_id,
                next_turn,
                added_by_fk,
                now_iso,
                now_iso,
            ),
        )
        row = conn.execute("SELECT * FROM consumables WHERE id = ?;", (item_id,)).fetchone()
        assert row is not None

    if sync_ha_todo and core_client is not None and ha_todo_entity_id:
        with contextlib.suppress(Exception):
            await core_client.todo_add_item(ha_todo_entity_id, name, description=brand_note)
            with begin_immediate(conn):
                conn.execute(
                    "UPDATE consumables SET ha_todo_item_uid = ? WHERE id = ?;",
                    (name, item_id),
                )
            row = conn.execute("SELECT * FROM consumables WHERE id = ?;", (item_id,)).fetchone()
            assert row is not None

    return _row_to_consumable(row)


def update_consumable(
    conn: sqlite3.Connection,
    item_id: str,
    patch: dict[str, Any],
) -> dict[str, Any]:
    with begin_immediate(conn):
        existing = conn.execute("SELECT * FROM consumables WHERE id = ?;", (item_id,)).fetchone()
        if existing is None:
            raise ConsumableError(404, "consumable_not_found", f"Consumable {item_id!r} not found")
        allowed = {
            "name",
            "category",
            "quantity",
            "unit",
            "brand_note",
            "urgency",
            "preferred_store",
            "nfc_tag_id",
            "stock_qty",
            "min_stock_qty",
            "par_level_qty",
            "barcode_ean",
            "best_before_date",
            "cost_mode",
            "funding_source",
            "status",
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
            params.append(item_id)
            conn.execute(
                f"UPDATE consumables SET {', '.join(updates)} WHERE id = ?;", tuple(params)
            )
        updated = conn.execute("SELECT * FROM consumables WHERE id = ?;", (item_id,)).fetchone()
        assert updated is not None
        return _row_to_consumable(updated)


def delete_consumable(conn: sqlite3.Connection, item_id: str) -> None:
    with begin_immediate(conn):
        existing = conn.execute("SELECT id FROM consumables WHERE id = ?;", (item_id,)).fetchone()
        if existing is None:
            raise ConsumableError(404, "consumable_not_found", f"Consumable {item_id!r} not found")
        has_purchases = conn.execute(
            "SELECT 1 FROM consumable_purchases WHERE consumable_id = ? LIMIT 1;", (item_id,)
        ).fetchone()
        if has_purchases is not None:
            conn.execute(
                "UPDATE consumables SET status = 'ARCHIVED', updated_at = ? WHERE id = ?;",
                (_utc_now_iso(), item_id),
            )
        else:
            conn.execute("DELETE FROM consumables WHERE id = ?;", (item_id,))


async def mark_consumable_bought(
    conn: sqlite3.Connection,
    *,
    item_id: str,
    funding_source: str,
    bought_by_resident_id: str | None,
    amount_cents: int | None,
    purchased_qty: float | None,
    receipt_attachment_id: str | None,
    caller_resident_id: str,
    caller_ha_user_id: str | None,
    caller_display_name: str,
    auth_channel: str,
    is_kiosk: bool,
    ledger: LedgerServiceProtocol | None = None,
    action_queue: ActionQueueProtocol | None = None,
    core_client: Any = None,
    audit: AuditLogger | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, dict[str, Any]]:
    now_iso = _utc_now_iso()
    buyer_id = bought_by_resident_id or caller_resident_id
    if is_kiosk and not bought_by_resident_id:
        # Kiosk device is not a resident row; pick next_turn or first active admin/member
        buyer_row = conn.execute(
            "SELECT next_turn_resident_id FROM consumables WHERE id = ?;", (item_id,)
        ).fetchone()
        if buyer_row and buyer_row["next_turn_resident_id"]:
            buyer_id = str(buyer_row["next_turn_resident_id"])
        else:
            first_res = conn.execute(
                "SELECT id FROM residents WHERE is_active = 1 AND role IN ('admin','member') ORDER BY created_at ASC LIMIT 1;"
            ).fetchone()
            if first_res:
                buyer_id = str(first_res["id"])

    item_row = conn.execute("SELECT * FROM consumables WHERE id = ?;", (item_id,)).fetchone()
    if item_row is None:
        raise ConsumableError(404, "consumable_not_found", f"Consumable {item_id!r} not found")

    # Kiosk BearerAuth Guardrail: financial splits queue into pending_action_queue (202 Accepted)
    if (
        is_kiosk
        and funding_source in {"equal_split", "house_kitty"}
        and amount_cents is not None
        and amount_cents > 0
    ):
        if action_queue is None:
            raise ConsumableError(
                500, "action_queue_unavailable", "ActionQueue service unavailable"
            )
        target_res = conn.execute(
            "SELECT id FROM residents WHERE id = ? AND is_active = 1;", (buyer_id,)
        ).fetchone()
        if target_res is None:
            raise ConsumableError(
                400, "resident_required", "Valid resident_id is required to queue Kiosk purchase"
            )
        ver_row = conn.execute(
            """
            SELECT COALESCE(MAX(entity_version), 0) + 1 AS next_ver
            FROM pending_action_queue
            WHERE resident_id = ? AND domain = 'PAYMENT' AND entity_id = ?;
            """,
            (buyer_id, item_id),
        ).fetchone()
        next_ver = int(ver_row["next_ver"]) if ver_row else 1
        title = f"Confirm {item_row['name']} purchase (${amount_cents / 100:.2f})"
        message = (
            f"Kitchen Kiosk logged {item_row['name']} ({funding_source}, "
            f"{amount_cents} cents). Confirm to post to ledger."
        )
        actions = [
            {"action": f"SH_PAYMENT_{item_id}_CONFIRM", "title": "Confirm Split"},
            {"action": f"SH_PAYMENT_{item_id}_REJECT", "title": "Dismiss"},
        ]
        pa_id = action_queue.enqueue_pending_action(
            conn,
            resident_id=buyer_id,
            domain="PAYMENT",
            entity_id=item_id,
            entity_version=next_ver,
            title=title,
            message=message,
            actions=actions,
        )
        pa_row = conn.execute(
            "SELECT * FROM pending_action_queue WHERE id = ?;", (pa_id,)
        ).fetchone()
        assert pa_row is not None
        return (
            202,
            {
                "id": str(pa_row["id"]),
                "resident_id": str(pa_row["resident_id"]),
                "domain": str(pa_row["domain"]),
                "entity_id": str(pa_row["entity_id"]),
                "entity_version": int(pa_row["entity_version"]),
                "notification_tag": str(pa_row["notification_tag"]),
                "title": str(pa_row["title"]),
                "message": str(pa_row["message"]),
                "actions": json.loads(str(pa_row["actions_json"])),
                "status": str(pa_row["status"]),
                "resolved_action_id": pa_row["resolved_action_id"],
                "resolved_at": pa_row["resolved_at"],
                "created_at": str(pa_row["created_at"]),
            },
        )

    hs = conn.execute(
        "SELECT default_currency, ha_todo_entity_id FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    currency = str(hs["default_currency"]) if hs else "AUD"
    ha_todo_entity_id = str(hs["ha_todo_entity_id"]) if hs and hs["ha_todo_entity_id"] else None

    with begin_immediate(conn):
        buyer_exists = conn.execute(
            "SELECT id FROM residents WHERE id = ?;", (buyer_id,)
        ).fetchone()
        if buyer_exists is None:
            raise ConsumableError(400, "invalid_resident", f"Resident {buyer_id!r} not found")

        journal_entry_id: str | None = None
        if (
            funding_source in {"equal_split", "house_kitty"}
            and amount_cents is not None
            and amount_cents > 0
            and ledger is not None
        ):
            journal_entry_id = ledger.post_consumable_purchase(
                conn,
                house_id="default",
                consumable_id=item_id,
                bought_by_resident_id=buyer_id,
                amount_cents=amount_cents,
                currency=currency,
                funding_source=funding_source,
                effective_date=now_iso[:10],
                actor_user_id=caller_ha_user_id or caller_resident_id,
                auth_channel=auth_channel,
                memo=f"Consumable: {item_row['name']}",
                idempotency_key=idempotency_key,
            )

        purchase_id = f"cp_{uuid.uuid4().hex[:16]}"
        conn.execute(
            """
            INSERT INTO consumable_purchases (
                id, consumable_id, bought_by_resident_id, amount_cents, currency,
                funding_source, receipt_attachment_id, journal_entry_id, purchased_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                purchase_id,
                item_id,
                buyer_id,
                amount_cents,
                currency,
                funding_source,
                receipt_attachment_id,
                journal_entry_id,
                now_iso,
            ),
        )

        new_stock = item_row["stock_qty"]
        if purchased_qty is not None:
            new_stock = float(item_row["stock_qty"] or 0.0) + float(purchased_qty)
        elif item_row["par_level_qty"] is not None:
            new_stock = float(item_row["par_level_qty"])

        next_turn = _advance_buyer_turn(conn, buyer_id)
        conn.execute(
            """
            UPDATE consumables
               SET status = 'IN_STOCK',
                   stock_qty = ?,
                   last_bought_by_resident_id = ?,
                   next_turn_resident_id = ?,
                   last_bought_at = ?,
                   ha_todo_item_uid = NULL,
                   updated_at = ?
             WHERE id = ?;
            """,
            (new_stock, buyer_id, next_turn, now_iso, now_iso, item_id),
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=caller_ha_user_id,
            actor_resident_id=caller_resident_id,
            actor_display_name=caller_display_name,
            auth_channel=auth_channel,
            action="consumable.bought",
            entity_type="consumable",
            entity_id=item_id,
            diff={
                "funding_source": funding_source,
                "amount_cents": amount_cents,
                "journal_entry_id": journal_entry_id,
            },
        )
        updated = conn.execute("SELECT * FROM consumables WHERE id = ?;", (item_id,)).fetchone()
        assert updated is not None

    if core_client is not None and ha_todo_entity_id and item_row["ha_todo_item_uid"]:
        with contextlib.suppress(Exception):
            await core_client.todo_update_item(
                ha_todo_entity_id, str(item_row["ha_todo_item_uid"]), status="completed"
            )

    return (200, _row_to_consumable(updated))


async def consume_consumable_stock(
    conn: sqlite3.Connection,
    *,
    item_id: str,
    delta_qty: float = 1.0,
    core_client: Any = None,
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    ha_todo_entity_id: str | None = None
    auto_restocked = False

    with begin_immediate(conn):
        row = conn.execute("SELECT * FROM consumables WHERE id = ?;", (item_id,)).fetchone()
        if row is None:
            raise ConsumableError(404, "consumable_not_found", f"Consumable {item_id!r} not found")
        cur_stock = float(row["stock_qty"] or 0.0)
        new_stock = max(0.0, cur_stock - delta_qty)
        new_status = str(row["status"])
        if row["min_stock_qty"] is not None and new_stock <= float(row["min_stock_qty"]):
            new_status = "NEEDED"
            auto_restocked = True
        conn.execute(
            "UPDATE consumables SET stock_qty = ?, status = ?, updated_at = ? WHERE id = ?;",
            (new_stock, new_status, now_iso, item_id),
        )
        hs = conn.execute(
            "SELECT ha_todo_entity_id FROM house_settings WHERE house_id = 'default';"
        ).fetchone()
        if hs and hs["ha_todo_entity_id"]:
            ha_todo_entity_id = str(hs["ha_todo_entity_id"])
        updated = conn.execute("SELECT * FROM consumables WHERE id = ?;", (item_id,)).fetchone()
        assert updated is not None

    if (
        auto_restocked
        and core_client is not None
        and ha_todo_entity_id
        and not updated["ha_todo_item_uid"]
    ):
        with contextlib.suppress(Exception):
            await core_client.todo_add_item(ha_todo_entity_id, str(updated["name"]))

    return _row_to_consumable(updated)


async def scan_consumable_barcode(
    conn: sqlite3.Connection,
    *,
    barcode_ean: str,
    action: str,
    default_name: str | None = None,
    caller_resident_id: str | None = None,
    core_client: Any = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM consumables WHERE barcode_ean = ? AND status != 'ARCHIVED' LIMIT 1;",
        (barcode_ean,),
    ).fetchone()
    if row is None:
        if action in {"mark_needed", "restock"} and default_name:
            return await create_consumable(
                conn,
                name=default_name,
                barcode_ean=barcode_ean,
                added_by_resident_id=caller_resident_id,
                core_client=core_client,
            )
        raise ConsumableError(
            404, "barcode_not_found", f"No consumable matching barcode {barcode_ean!r}"
        )

    if action == "lookup":
        return _row_to_consumable(row)

    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        if action == "mark_needed":
            conn.execute(
                "UPDATE consumables SET status = 'NEEDED', updated_at = ? WHERE id = ?;",
                (now_iso, str(row["id"])),
            )
        elif action == "restock":
            new_stock = float(row["stock_qty"] or 0.0) + 1.0
            conn.execute(
                "UPDATE consumables SET status = 'IN_STOCK', stock_qty = ?, updated_at = ? WHERE id = ?;",
                (new_stock, now_iso, str(row["id"])),
            )
        updated = conn.execute(
            "SELECT * FROM consumables WHERE id = ?;", (str(row["id"]),)
        ).fetchone()
        assert updated is not None
        return _row_to_consumable(updated)


async def send_shopping_trip_ping(
    conn: sqlite3.Connection,
    *,
    store_name: str,
    eta_minutes: int,
    sender_resident_id: str,
    sender_display_name: str,
    core_client: Any = None,
) -> int:
    rows = conn.execute(
        """
        SELECT id, ha_notify_service
        FROM residents
        WHERE house_id = 'default' AND is_active = 1
          AND role IN ('admin', 'member') AND id != ? AND ha_notify_service IS NOT NULL;
        """,
        (sender_resident_id,),
    ).fetchall()
    notified = 0
    for r in rows:
        svc = str(r["ha_notify_service"])
        if core_client is not None:
            with contextlib.suppress(Exception):
                await core_client.call_notify(
                    svc,
                    {
                        "title": f"{sender_display_name} is heading to {store_name}",
                        "message": f"Leaving in ~{eta_minutes} min — add any needed supplies in ShareHouse!",
                        "data": {"tag": "SH_SHOPPING_PING", "url": "/sharehouse/supplies"},
                    },
                )
        notified += 1
    return notified
