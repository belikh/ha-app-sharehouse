"""Companion App actionable notifications (<=3 actions, SH_<DOMAIN>_<ENTITY_ID>_<ACTION>) & iOS#6266 ActionQueue."""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sharehouse.contracts import ActionQueueProtocol
from sharehouse.db.engine import DatabaseManager, begin_immediate
from sharehouse.ha.core_client import HaCoreClient
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import CallerIdentity, ensure_not_guest_expired
from sharehouse.security.vault import VaultLockedError

logger = logging.getLogger(__name__)

MAX_ACTIONS_PER_NOTIFICATION = 3
_VALID_DOMAINS = frozenset({"BILL", "PAY", "PAYMENT", "CHORE", "SETTLE", "CDR", "BANK", "PRIVACY"})
_ACTION_PARSE_RE = re.compile(
    r"^SH_(?P<domain>BILL|PAYMENT|PAY|CHORE|SETTLE|CDR|BANK|PRIVACY)_"
    r"(?P<entity_id>[A-Za-z0-9_-]+)_"
    r"(?P<action>MARK_PAID|APPROVE|DISMISS|DISPUTE|CONFIRM|REJECT|COMPLETE|SWAP|SKIP|RENEW|SNOOZE)$"
)
_GENERIC_ACTION_RE = re.compile(r"^SH_[A-Z]+_[A-Za-z0-9_-]+_[A-Z0-9_]+$")


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_action_id(raw_action: str) -> tuple[str, str, str]:
    """Parse canonical SH_<DOMAIN>_<ENTITY_ID>_<ACTION> into (domain, entity_id, action)."""
    m = _ACTION_PARSE_RE.fullmatch(raw_action)
    if m is not None:
        return m.group("domain"), m.group("entity_id"), m.group("action")
    if _GENERIC_ACTION_RE.fullmatch(raw_action):
        parts = raw_action.split("_", 3)
        if len(parts) == 4 and parts[1] in _VALID_DOMAINS:
            return parts[1], parts[2], parts[3]
    raise ValueError(f"Invalid ShareHouse actionable notification ID: {raw_action!r}")


def validate_notification_actions(actions: list[dict[str, Any]]) -> None:
    """Enforce Android 3-action cap and canonical SH_<DOMAIN>_<ENTITY_ID>_<ACTION> grammar."""
    if len(actions) > MAX_ACTIONS_PER_NOTIFICATION:
        raise ValueError(
            f"Android Companion App supports max {MAX_ACTIONS_PER_NOTIFICATION} actions; got {len(actions)}"
        )
    for act in actions:
        action_id = str(act.get("action") or "")
        if not action_id:
            raise ValueError("Action entry must define non-empty 'action'")
        if action_id == "URI":
            if not act.get("uri"):
                raise ValueError("URI action must include 'uri'")
            continue
        parse_action_id(action_id)


class ActionQueue(ActionQueueProtocol):
    """Implements ActionQueueProtocol backed by pending_action_queue (iOS#6266 + Kiosk)."""

    def enqueue_pending_action(
        self,
        conn: sqlite3.Connection,
        resident_id: str,
        domain: str,
        entity_id: str,
        entity_version: int,
        title: str,
        message: str,
        actions: list[dict[str, str]],
    ) -> str:
        if domain not in _VALID_DOMAINS:
            raise ValueError(f"Invalid pending_action_queue domain: {domain!r}")
        validate_notification_actions(list(actions))
        tag = f"SH_{domain}_{entity_id}"
        now_iso = _utc_now_iso()
        normalized_actions = [
            {"action": str(a["action"]), "title": str(a.get("title") or a["action"])}
            for a in actions
        ]
        actions_json = json.dumps(normalized_actions, separators=(",", ":"))

        def _write() -> str:
            existing = conn.execute(
                """
                SELECT id FROM pending_action_queue
                WHERE resident_id = ? AND domain = ? AND entity_id = ? AND entity_version = ?;
                """,
                (resident_id, domain, entity_id, entity_version),
            ).fetchone()
            if existing is not None:
                return str(existing["id"])
            action_id = f"pa_{uuid.uuid4().hex[:16]}"
            conn.execute(
                """
                INSERT INTO pending_action_queue (
                    id, resident_id, domain, entity_id, entity_version,
                    notification_tag, title, message, actions_json, status,
                    resolved_action_id, resolved_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', NULL, NULL, ?, ?);
                """,
                (
                    action_id,
                    resident_id,
                    domain,
                    entity_id,
                    entity_version,
                    tag,
                    title,
                    message,
                    actions_json,
                    now_iso,
                    now_iso,
                ),
            )
            return action_id

        if conn.in_transaction:
            return _write()
        with begin_immediate(conn):
            return _write()

    def resolve_pending_action(
        self,
        conn: sqlite3.Connection,
        action_id: str,
        resident_id: str,
        chosen_action: str,
    ) -> dict[str, Any]:
        def _resolve() -> dict[str, Any]:
            row = conn.execute(
                "SELECT * FROM pending_action_queue WHERE id = ?;",
                (action_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Pending action {action_id!r} not found")
            if str(row["resident_id"]) != resident_id:
                caller = conn.execute(
                    "SELECT role FROM residents WHERE id = ?;", (resident_id,)
                ).fetchone()
                if caller is None or str(caller["role"]) != "admin":
                    raise PermissionError("Cannot resolve another resident's pending action")

            if str(row["status"]) != "PENDING":
                return dict(row)

            now_iso = _utc_now_iso()
            upper_act = chosen_action.upper()
            new_status = (
                "DISMISSED"
                if (
                    chosen_action.lower() in {"dismiss", "reject", "cancel"}
                    or upper_act.endswith(("_REJECT", "_DISMISS"))
                )
                else "RESOLVED"
            )
            conn.execute(
                """
                UPDATE pending_action_queue
                   SET status = ?, resolved_action_id = ?, resolved_at = ?, updated_at = ?
                 WHERE id = ?;
                """,
                (new_status, chosen_action, now_iso, now_iso, action_id),
            )
            updated = conn.execute(
                "SELECT * FROM pending_action_queue WHERE id = ?;", (action_id,)
            ).fetchone()
            assert updated is not None
            return dict(updated)

        if conn.in_transaction:
            return _resolve()
        with begin_immediate(conn):
            return _resolve()


class ActionablePushService:
    """Dispatches capped actionable push notifications and verifies WS callbacks."""

    def __init__(
        self,
        *,
        db: DatabaseManager,
        core_client: HaCoreClient,
        action_queue: ActionQueue,
        audit: AuditLogger,
    ) -> None:
        self.db = db
        self.core_client = core_client
        self.action_queue = action_queue
        self.audit = audit

    async def dispatch_notification(
        self,
        *,
        resident_id: str,
        domain: str,
        entity_id: str,
        title: str,
        message: str,
        actions: list[dict[str, Any]],
        notify_service: str | None = None,
        entity_version: int = 1,
        url: str | None = None,
        group: str | None = None,
    ) -> str:
        validate_notification_actions(actions)
        tag = f"SH_{domain}_{entity_id}"

        with self.db.raw_connection() as conn:
            simple_actions = [
                {"action": str(a["action"]), "title": str(a.get("title") or a["action"])}
                for a in actions
            ]
            queue_id = self.action_queue.enqueue_pending_action(
                conn,
                resident_id=resident_id,
                domain=domain,
                entity_id=entity_id,
                entity_version=entity_version,
                title=title,
                message=message,
                actions=simple_actions,
            )
            service_target = notify_service
            if not service_target:
                row = conn.execute(
                    "SELECT ha_notify_service FROM residents WHERE id = ?;",
                    (resident_id,),
                ).fetchone()
                if row is not None and row["ha_notify_service"]:
                    service_target = str(row["ha_notify_service"])

        if service_target:
            data_block: dict[str, Any] = {
                "tag": tag,
                "group": group or f"sharehouse_{domain.lower()}",
                "actions": actions,
            }
            if url:
                data_block["url"] = url
                data_block["clickAction"] = url
            payload = {"title": title, "message": message, "data": data_block}
            try:
                await self.core_client.call_notify(service_target, payload)
            except Exception as exc:
                logger.warning("Failed to send mobile_app notify to %s: %s", service_target, exc)
        return queue_id

    async def send_receipt_clear(
        self,
        *,
        notify_service: str | None,
        tag: str,
        title: str,
        message: str,
        group: str = "sharehouse",
    ) -> None:
        if not notify_service:
            return
        payload = {
            "title": title,
            "message": message,
            "data": {"tag": tag, "group": group, "actions": []},
        }
        try:
            await self.core_client.call_notify(notify_service, payload)
        except Exception as exc:
            logger.warning("Failed to clear notification tag %s: %s", tag, exc)

    def _audit_push(
        self,
        conn: sqlite3.Connection,
        *,
        actor_ha_user_id: str | None,
        actor_resident_id: str | None,
        actor_display_name: str,
        action: str,
        entity_type: str,
        entity_id: str,
        diff: dict[str, Any],
        in_existing_transaction: bool = False,
    ) -> None:
        with contextlib.suppress(VaultLockedError):
            self.audit.log_event(
                conn,
                actor_ha_user_id=actor_ha_user_id,
                actor_resident_id=actor_resident_id,
                actor_display_name=actor_display_name,
                auth_channel="actionable_notification",
                action=action,
                entity_type=entity_type,
                entity_id=entity_id,
                diff=diff,
                in_existing_transaction=in_existing_transaction,
            )

    async def handle_mobile_app_notification_action(
        self,
        conn: sqlite3.Connection,
        event: dict[str, Any],
        *,
        event_bus: Any = None,
        ledger: Any = None,
    ) -> dict[str, Any]:
        """Handle HA WS mobile_app_notification_action verifying event.context.user_id & RBAC."""
        data = event.get("data") or {}
        context = event.get("context") or {}
        raw_action = str(data.get("action") or "").strip()
        ha_user_id = str(context.get("user_id") or "").strip()

        if not raw_action:
            return {"handled": False, "status": "ignored", "reason": "empty_action"}

        try:
            domain, entity_id, verb = parse_action_id(raw_action)
        except ValueError:
            return {"handled": False, "status": "ignored", "reason": "non_sharehouse_action"}

        if not ha_user_id:
            self._audit_push(
                conn,
                actor_ha_user_id=None,
                actor_resident_id=None,
                actor_display_name="unknown",
                action="actionable_push.unauthorized",
                entity_type=domain.lower(),
                entity_id=entity_id,
                diff={"action_id": raw_action, "reason": "missing_context_user_id"},
            )
            return {"handled": False, "status": "unauthorized", "reason": "missing_context_user_id"}

        res_row = conn.execute(
            """
            SELECT id, display_name, role, is_active, expires_at, ha_notify_service
            FROM residents
            WHERE ha_user_id = ?;
            """,
            (ha_user_id,),
        ).fetchone()
        if res_row is None or int(res_row["is_active"]) == 0:
            self._audit_push(
                conn,
                actor_ha_user_id=ha_user_id,
                actor_resident_id=None,
                actor_display_name="unmapped",
                action="actionable_push.unauthorized",
                entity_type=domain.lower(),
                entity_id=entity_id,
                diff={"action_id": raw_action, "reason": "unmapped_or_inactive_resident"},
            )
            return {"handled": False, "status": "unauthorized", "reason": "unmapped_resident"}

        resident_id = str(res_row["id"])
        display_name = str(res_row["display_name"])
        role = str(res_row["role"])
        notify_svc = str(res_row["ha_notify_service"]) if res_row["ha_notify_service"] else None

        if role == "guest":
            try:
                ident = CallerIdentity(
                    resident_id=resident_id,
                    display_name=display_name,
                    role="guest",
                    ha_user_id=ha_user_id,
                    auth_channel="actionable_notification",
                    is_active=True,
                    expires_at=res_row["expires_at"],
                )
                ensure_not_guest_expired(ident)
            except Exception:
                self._audit_push(
                    conn,
                    actor_ha_user_id=ha_user_id,
                    actor_resident_id=resident_id,
                    actor_display_name=display_name,
                    action="actionable_push.unauthorized",
                    entity_type=domain.lower(),
                    entity_id=entity_id,
                    diff={"action_id": raw_action, "reason": "guest_expired"},
                )
                return {"handled": False, "status": "forbidden", "reason": "guest_expired"}

        if role == "former_tenant":
            self._audit_push(
                conn,
                actor_ha_user_id=ha_user_id,
                actor_resident_id=resident_id,
                actor_display_name=display_name,
                action="actionable_push.forbidden",
                entity_type=domain.lower(),
                entity_id=entity_id,
                diff={"action_id": raw_action, "reason": "former_tenant_forbidden"},
            )
            return {"handled": False, "status": "forbidden", "reason": "former_tenant_forbidden"}

        # Strict RBAC per (domain, verb)
        admin_only = (
            (domain == "BILL" and verb in {"APPROVE", "DISMISS"})
            or (domain in {"PAYMENT", "PAY"} and verb in {"CONFIRM", "REJECT"})
            or (domain == "CDR" and verb in {"RENEW", "SNOOZE"})
        )
        if admin_only and role != "admin":
            self._audit_push(
                conn,
                actor_ha_user_id=ha_user_id,
                actor_resident_id=resident_id,
                actor_display_name=display_name,
                action="actionable_push.forbidden",
                entity_type=domain.lower(),
                entity_id=entity_id,
                diff={"action_id": raw_action, "role": role, "required": "admin"},
            )
            return {"handled": False, "status": "forbidden", "reason": "admin_required"}

        if role == "guest" and domain != "CHORE":
            self._audit_push(
                conn,
                actor_ha_user_id=ha_user_id,
                actor_resident_id=resident_id,
                actor_display_name=display_name,
                action="actionable_push.forbidden",
                entity_type=domain.lower(),
                entity_id=entity_id,
                diff={"action_id": raw_action, "role": role},
            )
            return {"handled": False, "status": "forbidden", "reason": "guest_forbidden"}

        # Execute domain action idempotently
        now_iso = _utc_now_iso()
        tag = f"SH_{domain}_{entity_id}"
        outcome: dict[str, Any] = {"handled": True, "status": "ok", "action_id": raw_action}

        if domain == "CHORE":
            from sharehouse.ops.chores import (
                complete_chore_occurrence,
                skip_chore_occurrence,
                swap_chore_occurrence,
            )

            occ = conn.execute(
                "SELECT assigned_resident_id FROM chore_assignments WHERE id = ?;",
                (entity_id,),
            ).fetchone()
            if occ is None:
                return {"handled": False, "status": "not_found", "reason": "chore_not_found"}
            assigned_id = occ["assigned_resident_id"]
            if role == "guest" and assigned_id != resident_id:
                self._audit_push(
                    conn,
                    actor_ha_user_id=ha_user_id,
                    actor_resident_id=resident_id,
                    actor_display_name=display_name,
                    action="actionable_push.forbidden",
                    entity_type="chore_assignment",
                    entity_id=entity_id,
                    diff={"action_id": raw_action, "reason": "guest_not_assigned"},
                )
                return {"handled": False, "status": "forbidden", "reason": "guest_not_assigned"}

            if verb == "COMPLETE":
                res = await complete_chore_occurrence(
                    conn,
                    occurrence_id=entity_id,
                    completed_by_resident_id=resident_id,
                    channel="actionable_notification",
                    actor_ha_user_id=ha_user_id,
                    actor_display_name=display_name,
                    auth_channel="actionable_notification",
                    event_bus=event_bus,
                    audit=self.audit,
                )
                outcome["occurrence"] = res
                await self.send_receipt_clear(
                    notify_service=notify_svc,
                    tag=tag,
                    title="Chore completed",
                    message=f"Marked '{res['chore_name']}' done.",
                    group="sharehouse_chores",
                )
            elif verb == "SKIP":
                res = skip_chore_occurrence(
                    conn,
                    occurrence_id=entity_id,
                    mode="snooze_1d",
                    reason="Snoozed via Companion App",
                    actor_resident_id=resident_id,
                    actor_ha_user_id=ha_user_id,
                    actor_display_name=display_name,
                    auth_channel="actionable_notification",
                    audit=self.audit,
                )
                outcome["occurrence"] = res
                await self.send_receipt_clear(
                    notify_service=notify_svc,
                    tag=tag,
                    title="Chore snoozed",
                    message="Snoozed until tomorrow.",
                    group="sharehouse_chores",
                )
            elif verb == "SWAP":
                res = swap_chore_occurrence(
                    conn,
                    occurrence_id=entity_id,
                    action="request",
                    actor_resident_id=resident_id,
                    actor_ha_user_id=ha_user_id,
                    actor_display_name=display_name,
                    auth_channel="actionable_notification",
                    target_resident_id=None,
                    note="Requested via Companion App",
                    audit=self.audit,
                )
                outcome["occurrence"] = res
                await self.send_receipt_clear(
                    notify_service=notify_svc,
                    tag=tag,
                    title="Swap requested",
                    message="Broadcast swap request to housemates.",
                    group="sharehouse_chores",
                )

        elif domain == "BILL":
            if verb == "APPROVE" and ledger is not None:
                entry_id = ledger.post_bill_approval(
                    conn, entity_id, ha_user_id, "actionable_notification"
                )
                outcome["journal_entry_id"] = entry_id
                await self.send_receipt_clear(
                    notify_service=notify_svc,
                    tag=f"SH_BILL_REVIEW_{entity_id}",
                    title="Bill approved",
                    message=f"Bill {entity_id} approved and posted.",
                    group="sharehouse_admin",
                )
            elif verb == "DISPUTE":
                reason = str(data.get("reply_text") or "Disputed via notification").strip()[:500]
                with begin_immediate(conn):
                    conn.execute(
                        """
                        INSERT INTO bill_disputes (
                            id, bill_id, opened_by_resident_id, reason, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'OPEN', ?, ?);
                        """,
                        (
                            f"disp_{uuid.uuid4().hex[:16]}",
                            entity_id,
                            resident_id,
                            reason,
                            now_iso,
                            now_iso,
                        ),
                    )
                    self._audit_push(
                        conn,
                        actor_ha_user_id=ha_user_id,
                        actor_resident_id=resident_id,
                        actor_display_name=display_name,
                        action="bill.disputed",
                        entity_type="bill",
                        entity_id=entity_id,
                        diff={"reason": reason},
                        in_existing_transaction=True,
                    )
                await self.send_receipt_clear(
                    notify_service=notify_svc,
                    tag=tag,
                    title="Dispute opened",
                    message=f"Added note on bill {entity_id}.",
                    group="sharehouse_bills",
                )
            elif verb == "MARK_PAID":
                # Create a payment claim for resident share
                split = conn.execute(
                    """
                    SELECT share_cents, paid_cents, b.currency
                    FROM bill_splits bs
                    JOIN bills b ON b.id = bs.bill_id
                    WHERE bs.bill_id = ? AND bs.resident_id = ? AND bs.status IN ('OPEN', 'PARTIALLY_PAID');
                    """,
                    (entity_id, resident_id),
                ).fetchone()
                if split is not None:
                    rem = max(0, int(split["share_cents"]) - int(split["paid_cents"]))
                    if rem > 0:
                        with begin_immediate(conn):
                            conn.execute(
                                """
                                INSERT INTO payment_claims (
                                    id, house_id, payment_type, status, amount_cents, currency,
                                    resident_id, bill_ids_json, effective_date,
                                    created_by_resident_id, created_at, updated_at
                                ) VALUES (?, 'default', 'resident_inflow', 'PENDING_CONFIRMATION', ?, ?, ?, ?, ?, ?, ?, ?);
                                """,
                                (
                                    f"pclaim_{uuid.uuid4().hex[:16]}",
                                    rem,
                                    str(split["currency"]),
                                    resident_id,
                                    json.dumps([entity_id]),
                                    now_iso[:10],
                                    resident_id,
                                    now_iso,
                                    now_iso,
                                ),
                            )
                await self.send_receipt_clear(
                    notify_service=notify_svc,
                    tag=tag,
                    title="Payment claim recorded",
                    message="Marked share paid (pending confirmation).",
                    group="sharehouse_bills",
                )

        elif domain in {"PAYMENT", "PAY"}:
            claim = conn.execute(
                "SELECT * FROM payment_claims WHERE id = ?;",
                (entity_id,),
            ).fetchone()
            if claim is not None:
                if str(claim["status"]) == "PENDING_CONFIRMATION":
                    bill_ids = json.loads(str(claim["bill_ids_json"] or "[]"))
                    if verb == "CONFIRM":
                        je_id: str | None = None
                        with begin_immediate(conn):
                            if ledger is not None:
                                ptype = str(claim["payment_type"])
                                if ptype == "resident_inflow" and claim["resident_id"]:
                                    je_id = ledger.post_payment_inflow(
                                        conn,
                                        house_id=str(claim["house_id"]),
                                        resident_id=str(claim["resident_id"]),
                                        amount_cents=int(claim["amount_cents"]),
                                        currency=str(claim["currency"]),
                                        effective_date=str(claim["effective_date"]),
                                        actor_user_id=ha_user_id,
                                        auth_channel="actionable_notification",
                                        bill_id=str(bill_ids[0]) if bill_ids else None,
                                        memo=f"Confirmed claim {entity_id}",
                                    )
                                elif ptype == "vendor_payment" and bill_ids:
                                    b_row = conn.execute(
                                        "SELECT vendor_id FROM bills WHERE id = ?;",
                                        (str(bill_ids[0]),),
                                    ).fetchone()
                                    if b_row and b_row["vendor_id"]:
                                        je_id = ledger.post_vendor_payment(
                                            conn,
                                            house_id=str(claim["house_id"]),
                                            vendor_id=str(b_row["vendor_id"]),
                                            bill_id=str(bill_ids[0]),
                                            amount_cents=int(claim["amount_cents"]),
                                            currency=str(claim["currency"]),
                                            effective_date=str(claim["effective_date"]),
                                            actor_user_id=ha_user_id,
                                            auth_channel="actionable_notification",
                                            memo=f"Confirmed vendor payment {entity_id}",
                                        )
                            conn.execute(
                                """
                                UPDATE payment_claims
                                   SET status = 'CONFIRMED',
                                       confirmed_by_resident_id = ?,
                                       confirmed_at = ?,
                                       journal_entry_id = COALESCE(?, journal_entry_id),
                                       updated_at = ?
                                 WHERE id = ?;
                                """,
                                (resident_id, now_iso, je_id, now_iso, entity_id),
                            )
                            self._audit_push(
                                conn,
                                actor_ha_user_id=ha_user_id,
                                actor_resident_id=resident_id,
                                actor_display_name=display_name,
                                action="payment.confirmed",
                                entity_type="payment_claim",
                                entity_id=entity_id,
                                diff={
                                    "journal_entry_id": je_id,
                                    "amount_cents": int(claim["amount_cents"]),
                                },
                                in_existing_transaction=True,
                            )
                        outcome["journal_entry_id"] = je_id
                        outcome["claim_status"] = "CONFIRMED"
                        if event_bus is not None and je_id is not None and claim["resident_id"]:
                            await event_bus.emit_ha_event(
                                "sharehouse_payment_confirmed",
                                {
                                    "journal_entry_id": je_id,
                                    "resident_id": str(claim["resident_id"]),
                                    "bill_id": str(bill_ids[0]) if bill_ids else None,
                                    "amount_cents": int(claim["amount_cents"]),
                                    "currency": str(claim["currency"]),
                                    "confirmed_by_user_id": ha_user_id,
                                },
                            )
                    elif verb == "REJECT":
                        reason = str(
                            data.get("reply_text") or "Rejected via Companion App"
                        ).strip()[:300]
                        with begin_immediate(conn):
                            conn.execute(
                                """
                                UPDATE payment_claims
                                   SET status = 'REJECTED', rejection_reason = ?, updated_at = ?
                                 WHERE id = ?;
                                """,
                                (reason, now_iso, entity_id),
                            )
                            self._audit_push(
                                conn,
                                actor_ha_user_id=ha_user_id,
                                actor_resident_id=resident_id,
                                actor_display_name=display_name,
                                action="payment.rejected",
                                entity_type="payment_claim",
                                entity_id=entity_id,
                                diff={"reason": reason},
                                in_existing_transaction=True,
                            )
                        outcome["claim_status"] = "REJECTED"
                await self.send_receipt_clear(
                    notify_service=notify_svc,
                    tag=tag,
                    title=f"Payment {verb.lower()}ed",
                    message=f"Payment claim {entity_id} {verb.lower()}ed.",
                    group="sharehouse_payments",
                )
            else:
                # Check if entity_id refers to a Kiosk-queued consumable purchase
                cons_row = conn.execute(
                    "SELECT * FROM consumables WHERE id = ?;", (entity_id,)
                ).fetchone()
                if cons_row is None:
                    return {"handled": False, "status": "not_found", "reason": "payment_not_found"}

                pa_row = conn.execute(
                    """
                    SELECT * FROM pending_action_queue
                    WHERE domain IN ('PAYMENT', 'PAY') AND entity_id = ? AND status = 'PENDING'
                    ORDER BY created_at DESC LIMIT 1;
                    """,
                    (entity_id,),
                ).fetchone()
                buyer_res_id = str(pa_row["resident_id"]) if pa_row is not None else resident_id
                funding_source = str(
                    data.get("funding_source") or cons_row["funding_source"] or "equal_split"
                )
                amt_cents = int(data["amount_cents"]) if data.get("amount_cents") is not None else 0
                if pa_row is not None and amt_cents <= 0:
                    m_pa = re.search(
                        r"\((equal_split|house_kitty),\s*(\d+)\s*cents\)",
                        str(pa_row["message"]),
                    )
                    if m_pa is not None:
                        funding_source = m_pa.group(1)
                        amt_cents = int(m_pa.group(2))

                if verb == "CONFIRM":
                    hs = conn.execute(
                        "SELECT default_currency FROM house_settings WHERE house_id = 'default';"
                    ).fetchone()
                    currency = str(hs["default_currency"]) if hs else "AUD"
                    je_cons_id: str | None = None
                    with begin_immediate(conn):
                        if ledger is not None and amt_cents > 0:
                            je_cons_id = ledger.post_consumable_purchase(
                                conn,
                                house_id="default",
                                consumable_id=entity_id,
                                bought_by_resident_id=buyer_res_id,
                                amount_cents=amt_cents,
                                currency=currency,
                                funding_source=funding_source,
                                effective_date=now_iso[:10],
                                actor_user_id=ha_user_id,
                                auth_channel="actionable_notification",
                                memo=f"Consumable: {cons_row['name']}",
                            )
                        conn.execute(
                            """
                            INSERT INTO consumable_purchases (
                                id, consumable_id, bought_by_resident_id, amount_cents, currency,
                                funding_source, journal_entry_id, purchased_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                            """,
                            (
                                f"cp_{uuid.uuid4().hex[:16]}",
                                entity_id,
                                buyer_res_id,
                                amt_cents if amt_cents > 0 else None,
                                currency,
                                funding_source,
                                je_cons_id,
                                now_iso,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE consumables
                               SET status = 'IN_STOCK',
                                   last_bought_by_resident_id = ?,
                                   last_bought_at = ?,
                                   updated_at = ?
                             WHERE id = ?;
                            """,
                            (buyer_res_id, now_iso, now_iso, entity_id),
                        )
                        self._audit_push(
                            conn,
                            actor_ha_user_id=ha_user_id,
                            actor_resident_id=resident_id,
                            actor_display_name=display_name,
                            action="consumable.purchase_confirmed",
                            entity_type="consumable",
                            entity_id=entity_id,
                            diff={
                                "amount_cents": amt_cents,
                                "funding_source": funding_source,
                                "journal_entry_id": je_cons_id,
                            },
                            in_existing_transaction=True,
                        )
                    outcome["journal_entry_id"] = je_cons_id
                    outcome["consumable_status"] = "IN_STOCK"
                elif verb == "REJECT":
                    with begin_immediate(conn):
                        self._audit_push(
                            conn,
                            actor_ha_user_id=ha_user_id,
                            actor_resident_id=resident_id,
                            actor_display_name=display_name,
                            action="consumable.purchase_rejected",
                            entity_type="consumable",
                            entity_id=entity_id,
                            diff={"reason": "rejected_via_actionable_push"},
                            in_existing_transaction=True,
                        )
                    outcome["consumable_status"] = "REJECTED"

                await self.send_receipt_clear(
                    notify_service=notify_svc,
                    tag=tag,
                    title=f"Supply purchase {verb.lower()}ed",
                    message=f"{cons_row['name']} ({verb.lower()}ed).",
                    group="sharehouse_payments",
                )

        elif domain == "CDR":
            with begin_immediate(conn):
                if verb == "RENEW":
                    new_exp = (datetime.now(UTC) + timedelta(days=365)).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                    conn.execute(
                        """
                        UPDATE bank_connections
                           SET cdr_consent_granted_at = ?, cdr_consent_expires_at = ?,
                               last_consent_reminder_stage = NULL, status = 'ACTIVE', updated_at = ?
                         WHERE id = ?;
                        """,
                        (now_iso, new_exp, now_iso, entity_id),
                    )
                self._audit_push(
                    conn,
                    actor_ha_user_id=ha_user_id,
                    actor_resident_id=resident_id,
                    actor_display_name=display_name,
                    action=f"cdr.consent_{verb.lower()}",
                    entity_type="bank_connection",
                    entity_id=entity_id,
                    diff={"verb": verb},
                    in_existing_transaction=True,
                )
            await self.send_receipt_clear(
                notify_service=notify_svc,
                tag=tag,
                title=f"CDR consent {verb.lower()}",
                message=f"Updated connection {entity_id}.",
                group="sharehouse_admin",
            )

        # Resolve any matching pending_action_queue entries for this domain/entity_id
        with begin_immediate(conn):
            if role == "admin":
                pending_rows = conn.execute(
                    """
                    SELECT id FROM pending_action_queue
                    WHERE domain = ? AND entity_id = ? AND status = 'PENDING';
                    """,
                    (domain, entity_id),
                ).fetchall()
            else:
                pending_rows = conn.execute(
                    """
                    SELECT id FROM pending_action_queue
                    WHERE resident_id = ? AND domain = ? AND entity_id = ? AND status = 'PENDING';
                    """,
                    (resident_id, domain, entity_id),
                ).fetchall()
            for prow in pending_rows:
                self.action_queue.resolve_pending_action(
                    conn, str(prow["id"]), resident_id, raw_action
                )

        return outcome
