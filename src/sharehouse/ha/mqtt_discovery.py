"""Optional MQTT Discovery bridge (services: mqtt:want) with Parent/Child devices, LWT & ghost cleanup."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from typing import Any

from sharehouse.config import RuntimeOptions
from sharehouse.db.engine import DatabaseManager
from sharehouse.ha.core_client import HaCoreClient

logger = logging.getLogger(__name__)

AVAILABILITY_TOPIC = "sharehouse/status"
BIRTH_TOPIC = "homeassistant/status"


class MqttDiscoveryBridge:
    """Optional paho-mqtt Discovery publisher for sharehouse_hub + sharehouse_resident_<id>."""

    def __init__(
        self,
        *,
        options: RuntimeOptions,
        db: DatabaseManager,
        core_client: HaCoreClient,
        mqtt_client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.options = options
        self.db = db
        self.core_client = core_client
        self._mqtt_client_factory = mqtt_client_factory
        self._client: Any = None
        self.is_connected: bool = False
        self.published_messages: list[tuple[str, str, bool, int]] = []
        self._command_handlers: dict[str, Callable[[str], Awaitable[None] | None]] = {}

    def register_command_handler(
        self, action: str, handler: Callable[[str], Awaitable[None] | None]
    ) -> None:
        self._command_handlers[action] = handler

    def _publish_raw(self, topic: str, payload: str, *, retain: bool = True, qos: int = 1) -> None:
        self.published_messages.append((topic, payload, retain, qos))
        if len(self.published_messages) > 1000:
            self.published_messages = self.published_messages[-1000:]
        if self._client is not None:
            self._client.publish(topic, payload=payload, qos=qos, retain=retain)

    async def start(self) -> bool:
        """Connect to MQTT broker if mqtt_discovery_enabled and Supervisor mqtt service exists."""
        if not self.options.mqtt_discovery_enabled:
            logger.info("MQTT Discovery disabled in runtime options")
            return False

        svc = await self.core_client.get_mqtt_service_config()
        if svc is None:
            logger.info("MQTT broker service not available (mqtt:want); skipping MQTT Discovery")
            self.is_connected = False
            return False

        host = str(svc["host"])
        port = int(svc.get("port", 1883))
        username = svc.get("username")
        password = svc.get("password")

        try:
            if self._mqtt_client_factory is not None:
                client = self._mqtt_client_factory()
            else:
                import paho.mqtt.client as mqtt
                from paho.mqtt.enums import CallbackAPIVersion

                client = mqtt.Client(
                    callback_api_version=CallbackAPIVersion.VERSION2,
                    client_id="sharehouse_addon",
                )
            if username:
                client.username_pw_set(str(username), str(password) if password else None)
            client.will_set(AVAILABILITY_TOPIC, payload="offline", qos=1, retain=True)
            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_message = self._on_message
            client.connect(host, port, keepalive=60)
            client.loop_start()
            self._client = client
            self.is_connected = True
            self.publish_all_discovery_and_state()
            return True
        except Exception as exc:
            logger.info("MQTT connection skipped (%s); ShareHouse continuing without MQTT", exc)
            self.is_connected = False
            return False

    def stop(self) -> None:
        if self._client is not None:
            try:
                self._publish_raw(AVAILABILITY_TOPIC, "offline", retain=True, qos=1)
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass
            self._client = None
        self.is_connected = False

    def _on_connect(
        self, client: Any, _userdata: Any, _flags: Any, _rc: Any, _props: Any = None
    ) -> None:
        self.is_connected = True
        client.subscribe(BIRTH_TOPIC, qos=1)
        client.subscribe("sharehouse/cmd/+", qos=1)
        client.subscribe("sharehouse/banking/mobile_push", qos=1)
        self._publish_raw(AVAILABILITY_TOPIC, "online", retain=True, qos=1)

    def _on_disconnect(
        self, _client: Any, _userdata: Any, _flags: Any, _rc: Any, _props: Any = None
    ) -> None:
        self.is_connected = False

    def _on_message(self, _client: Any, _userdata: Any, msg: Any) -> None:
        topic = str(getattr(msg, "topic", ""))
        raw_payload = getattr(msg, "payload", b"")
        payload_str = (
            raw_payload.decode("utf-8", errors="replace")
            if isinstance(raw_payload, bytes)
            else str(raw_payload)
        )
        self.handle_incoming_message(topic, payload_str)

    def handle_incoming_message(self, topic: str, payload: str) -> None:
        """Handle HA Birth topic republish and sharehouse/cmd/<action> commands."""
        if topic == BIRTH_TOPIC and payload.strip().lower() == "online":
            self.publish_all_discovery_and_state()
            return
        if topic.startswith("sharehouse/cmd/"):
            action = topic.removeprefix("sharehouse/cmd/").strip()
            handler = self._command_handlers.get(action)
            if handler is not None:
                handler(payload)

    def _hub_device_block(self) -> dict[str, Any]:
        return {
            "identifiers": ["sharehouse_hub"],
            "name": "ShareHouse Hub",
            "manufacturer": "ShareHouse",
            "model": "ShareHouse HA App",
            "sw_version": "1.0.0",
            "configuration_url": "homeassistant://hassio/ingress/d49a5b82_sharehouse",
        }

    def _resident_device_block(self, resident_id: str, display_name: str) -> dict[str, Any]:
        return {
            "identifiers": [f"sharehouse_resident_{resident_id}"],
            "via_device": "sharehouse_hub",
            "name": f"ShareHouse — {display_name}",
            "manufacturer": "ShareHouse",
            "model": "ShareHouse Resident",
        }

    def build_discovery_configs(
        self,
        *,
        currency: str,
        residents: list[tuple[str, str]],
    ) -> list[tuple[str, dict[str, Any]]]:
        """Build canonical discovery config (topic, payload) pairs for Hub + Child residents."""
        hub = self._hub_device_block()
        configs: list[tuple[str, dict[str, Any]]] = [
            (
                "homeassistant/sensor/sharehouse_total_unpaid_bills/config",
                {
                    "name": "Total Unpaid Bills",
                    "unique_id": "sharehouse_total_unpaid_bills",
                    "object_id": "sharehouse_total_unpaid_bills",
                    "state_topic": "sharehouse/hub/total_unpaid_bills/state",
                    "json_attributes_topic": "sharehouse/hub/total_unpaid_bills/attributes",
                    "availability_topic": AVAILABILITY_TOPIC,
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "device_class": "monetary",
                    "unit_of_measurement": currency,
                    "icon": "mdi:receipt-text-outline",
                    "device": hub,
                },
            ),
            (
                "homeassistant/sensor/sharehouse_bills_awaiting_review/config",
                {
                    "name": "Bills Awaiting Review",
                    "unique_id": "sharehouse_bills_awaiting_review",
                    "object_id": "sharehouse_bills_awaiting_review",
                    "state_topic": "sharehouse/hub/bills_awaiting_review/state",
                    "availability_topic": AVAILABILITY_TOPIC,
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "state_class": "measurement",
                    "icon": "mdi:file-document-alert-outline",
                    "device": hub,
                },
            ),
            (
                "homeassistant/sensor/sharehouse_next_bill_due/config",
                {
                    "name": "Next Bill Due",
                    "unique_id": "sharehouse_next_bill_due",
                    "object_id": "sharehouse_next_bill_due",
                    "state_topic": "sharehouse/hub/next_bill_due/state",
                    "json_attributes_topic": "sharehouse/hub/next_bill_due/attributes",
                    "availability_topic": AVAILABILITY_TOPIC,
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "device_class": "timestamp",
                    "icon": "mdi:calendar-clock",
                    "device": hub,
                },
            ),
            (
                "homeassistant/binary_sensor/sharehouse_arrears_alert/config",
                {
                    "name": "Arrears Alert",
                    "unique_id": "sharehouse_arrears_alert",
                    "object_id": "sharehouse_arrears_alert",
                    "state_topic": "sharehouse/hub/arrears_alert/state",
                    "availability_topic": AVAILABILITY_TOPIC,
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "device_class": "problem",
                    "device": hub,
                },
            ),
            (
                "homeassistant/binary_sensor/sharehouse_email_sync_healthy/config",
                {
                    "name": "Email Sync Healthy",
                    "unique_id": "sharehouse_email_sync_healthy",
                    "object_id": "sharehouse_email_sync_healthy",
                    "state_topic": "sharehouse/hub/email_sync_healthy/state",
                    "availability_topic": AVAILABILITY_TOPIC,
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "payload_on": "ON",
                    "payload_off": "OFF",
                    "device_class": "connectivity",
                    "device": hub,
                },
            ),
            (
                "homeassistant/button/sharehouse_sync_emails_now/config",
                {
                    "name": "Sync Emails Now",
                    "unique_id": "sharehouse_sync_emails_now",
                    "object_id": "sharehouse_sync_emails_now",
                    "command_topic": "sharehouse/cmd/sync_email",
                    "payload_press": "PRESS",
                    "availability_topic": AVAILABILITY_TOPIC,
                    "payload_available": "online",
                    "payload_not_available": "offline",
                    "icon": "mdi:email-sync",
                    "device": hub,
                },
            ),
        ]

        for res_id, display_name in residents:
            dev = self._resident_device_block(res_id, display_name)
            configs.extend(
                [
                    (
                        f"homeassistant/sensor/sharehouse_resident_{res_id}_net_balance/config",
                        {
                            "name": "Net Balance",
                            "unique_id": f"sharehouse_resident_{res_id}_net_balance",
                            "object_id": f"sharehouse_resident_{res_id}_net_balance",
                            "state_topic": f"sharehouse/resident/{res_id}/net_balance/state",
                            "json_attributes_topic": f"sharehouse/resident/{res_id}/net_balance/attributes",
                            "availability_topic": AVAILABILITY_TOPIC,
                            "payload_available": "online",
                            "payload_not_available": "offline",
                            "device_class": "monetary",
                            "unit_of_measurement": currency,
                            "icon": "mdi:account-cash",
                            "device": dev,
                        },
                    ),
                    (
                        f"homeassistant/binary_sensor/sharehouse_resident_{res_id}_has_overdue/config",
                        {
                            "name": "Has Overdue",
                            "unique_id": f"sharehouse_resident_{res_id}_has_overdue",
                            "object_id": f"sharehouse_resident_{res_id}_has_overdue",
                            "state_topic": f"sharehouse/resident/{res_id}/has_overdue/state",
                            "availability_topic": AVAILABILITY_TOPIC,
                            "payload_available": "online",
                            "payload_not_available": "offline",
                            "payload_on": "ON",
                            "payload_off": "OFF",
                            "device_class": "problem",
                            "device": dev,
                        },
                    ),
                    (
                        f"homeassistant/sensor/sharehouse_resident_{res_id}_next_chore/config",
                        {
                            "name": "Next Chore",
                            "unique_id": f"sharehouse_resident_{res_id}_next_chore",
                            "object_id": f"sharehouse_resident_{res_id}_next_chore",
                            "state_topic": f"sharehouse/resident/{res_id}/next_chore/state",
                            "json_attributes_topic": f"sharehouse/resident/{res_id}/next_chore/attributes",
                            "availability_topic": AVAILABILITY_TOPIC,
                            "payload_available": "online",
                            "payload_not_available": "offline",
                            "icon": "mdi:broom",
                            "device": dev,
                        },
                    ),
                ]
            )
        return configs

    def remove_resident_entities(self, resident_id: str) -> list[str]:
        """Publish empty retained payload '' to remove ghost entities when a resident leaves."""
        topics = [
            f"homeassistant/sensor/sharehouse_resident_{resident_id}_net_balance/config",
            f"homeassistant/binary_sensor/sharehouse_resident_{resident_id}_has_overdue/config",
            f"homeassistant/sensor/sharehouse_resident_{resident_id}_next_chore/config",
        ]
        for topic in topics:
            self._publish_raw(topic, "", retain=True, qos=1)
        return topics

    async def publish_state(
        self,
        scope: str,
        metric: str,
        state: Any,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        state_str = state if isinstance(state, str) else json.dumps(state)
        self._publish_raw(f"sharehouse/{scope}/{metric}/state", state_str, retain=True, qos=1)
        if attributes is not None:
            self._publish_raw(
                f"sharehouse/{scope}/{metric}/attributes",
                json.dumps(attributes, separators=(",", ":")),
                retain=True,
                qos=1,
            )

    def publish_all_discovery_and_state(self, conn: sqlite3.Connection | None = None) -> None:
        """Publish discovery configs + current hub/resident states + online availability."""
        if conn is not None:
            self._publish_from_conn(conn)
            return
        with self.db.raw_connection() as db_conn:
            self._publish_from_conn(db_conn)

    def _publish_from_conn(self, conn: sqlite3.Connection) -> None:
        hs = conn.execute(
            "SELECT default_currency FROM house_settings WHERE house_id = 'default';"
        ).fetchone()
        currency = str(hs["default_currency"]) if hs else self.options.default_currency

        res_rows = conn.execute(
            "SELECT id, display_name FROM residents WHERE is_active = 1 AND role IN ('admin', 'member') ORDER BY id;"
        ).fetchall()
        residents = [(str(r["id"]), str(r["display_name"])) for r in res_rows]

        self._publish_raw(AVAILABILITY_TOPIC, "online", retain=True, qos=1)
        for topic, cfg in self.build_discovery_configs(currency=currency, residents=residents):
            self._publish_raw(
                topic,
                json.dumps(cfg, separators=(",", ":")),
                retain=True,
                qos=1,
            )

        # Hub states
        unpaid_row = conn.execute(
            """
            SELECT COALESCE(SUM(
                CASE
                    WHEN EXISTS (
                        SELECT 1 FROM bill_splits bs
                        WHERE bs.bill_id = b.id AND bs.status != 'VOIDED'
                    )
                    THEN MAX(
                        0,
                        b.total_amount_due_cents - COALESCE(
                            (SELECT SUM(bs.paid_cents) FROM bill_splits bs WHERE bs.bill_id = b.id AND bs.status != 'VOIDED'),
                            0
                        )
                    )
                    ELSE b.total_amount_due_cents
                END
            ), 0) AS total
            FROM bills b
            WHERE b.status IN ('APPROVED', 'PARTIALLY_PAID');
            """
        ).fetchone()
        unpaid_cents = int(unpaid_row["total"]) if unpaid_row else 0
        self._publish_raw(
            "sharehouse/hub/total_unpaid_bills/state",
            f"{unpaid_cents / 100:.2f}",
            retain=True,
            qos=1,
        )
        self._publish_raw(
            "sharehouse/hub/total_unpaid_bills/attributes",
            json.dumps({"total_unpaid_cents": unpaid_cents, "currency": currency}),
            retain=True,
            qos=1,
        )

        review_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM bills WHERE status = 'NEEDS_REVIEW';"
        ).fetchone()
        self._publish_raw(
            "sharehouse/hub/bills_awaiting_review/state",
            str(int(review_row["cnt"]) if review_row else 0),
            retain=True,
            qos=1,
        )

        next_bill = conn.execute(
            """
            SELECT vendor_name, due_date, total_amount_due_cents
            FROM bills
            WHERE status IN ('APPROVED', 'PARTIALLY_PAID') AND due_date IS NOT NULL
            ORDER BY due_date ASC LIMIT 1;
            """
        ).fetchone()
        if next_bill is not None:
            self._publish_raw(
                "sharehouse/hub/next_bill_due/state",
                f"{next_bill['due_date']}T00:00:00Z",
                retain=True,
                qos=1,
            )
            self._publish_raw(
                "sharehouse/hub/next_bill_due/attributes",
                json.dumps(
                    {
                        "vendor_name": str(next_bill["vendor_name"]),
                        "amount_cents": int(next_bill["total_amount_due_cents"]),
                    }
                ),
                retain=True,
                qos=1,
            )

        arrears_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM bills WHERE previous_balance_cents > 0 AND status IN ('NEEDS_REVIEW', 'APPROVED', 'PARTIALLY_PAID');"
        ).fetchone()
        self._publish_raw(
            "sharehouse/hub/arrears_alert/state",
            "ON" if (arrears_row and int(arrears_row["cnt"]) > 0) else "OFF",
            retain=True,
            qos=1,
        )

        email_err = conn.execute(
            "SELECT COUNT(*) AS cnt FROM email_accounts WHERE status = 'AUTH_ERROR';"
        ).fetchone()
        self._publish_raw(
            "sharehouse/hub/email_sync_healthy/state",
            "OFF" if (email_err and int(email_err["cnt"]) > 0) else "ON",
            retain=True,
            qos=1,
        )

        # Child resident states
        for res_id, _name in residents:
            bal_row = conn.execute(
                """
                SELECT COALESCE(SUM(debit_cents), 0) - COALESCE(SUM(credit_cents), 0) AS bal
                FROM ledger_lines ll
                JOIN journal_entries je ON je.id = ll.journal_entry_id
                WHERE je.is_posted = 1 AND ll.account_code = '1100' AND ll.resident_id = ?;
                """,
                (res_id,),
            ).fetchone()
            bal_cents = int(bal_row["bal"]) if bal_row else 0
            self._publish_raw(
                f"sharehouse/resident/{res_id}/net_balance/state",
                f"{bal_cents / 100:.2f}",
                retain=True,
                qos=1,
            )
            self._publish_raw(
                f"sharehouse/resident/{res_id}/net_balance/attributes",
                json.dumps({"net_balance_cents": bal_cents, "currency": currency}),
                retain=True,
                qos=1,
            )

            overdue_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM bill_splits
                WHERE resident_id = ? AND status IN ('OPEN', 'PARTIALLY_PAID')
                  AND due_date IS NOT NULL AND due_date < date('now');
                """,
                (res_id,),
            ).fetchone()
            self._publish_raw(
                f"sharehouse/resident/{res_id}/has_overdue/state",
                "ON" if (overdue_row and int(overdue_row["cnt"]) > 0) else "OFF",
                retain=True,
                qos=1,
            )

            next_chore = conn.execute(
                """
                SELECT c.name, ca.due_at, ca.effort_points_snapshot
                FROM chore_assignments ca
                JOIN chores c ON c.id = ca.chore_id
                WHERE ca.assigned_resident_id = ?
                  AND ca.status IN ('SCHEDULED', 'DUE', 'SNOOZED', 'OVERDUE_GENTLE', 'SWAPPED')
                ORDER BY ca.due_at ASC LIMIT 1;
                """,
                (res_id,),
            ).fetchone()
            self._publish_raw(
                f"sharehouse/resident/{res_id}/next_chore/state",
                str(next_chore["name"]) if next_chore else "None",
                retain=True,
                qos=1,
            )
            self._publish_raw(
                f"sharehouse/resident/{res_id}/next_chore/attributes",
                json.dumps(
                    {
                        "due_at": str(next_chore["due_at"]) if next_chore else None,
                        "effort_points": int(next_chore["effort_points_snapshot"])
                        if next_chore
                        else 0,
                    }
                ),
                retain=True,
                qos=1,
            )
