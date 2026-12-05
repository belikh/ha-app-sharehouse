"""Canonical 10 sharehouse_* HA custom event emitter and DomainEventBus."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sharehouse.contracts import DomainEventBusProtocol

if TYPE_CHECKING:
    from sharehouse.ha.actionable_push import ActionablePushService
    from sharehouse.ha.core_client import HaCoreClient
    from sharehouse.ha.mqtt_discovery import MqttDiscoveryBridge

logger = logging.getLogger(__name__)

CANONICAL_HA_EVENTS: frozenset[str] = frozenset(
    {
        "sharehouse_bill_received",
        "sharehouse_bill_needs_review",
        "sharehouse_bill_approved",
        "sharehouse_bill_due",
        "sharehouse_payment_matched",
        "sharehouse_payment_confirmed",
        "sharehouse_chore_due",
        "sharehouse_chore_completed",
        "sharehouse_cdr_consent_expiring",
        "sharehouse_arrears_detected",
    }
)


def _validate_event_payload(event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    if event_type not in CANONICAL_HA_EVENTS:
        raise ValueError(f"Unsupported HA event type: {event_type!r}")
    if payload.get("visibility_scope") == "PRIVATE_QUARANTINE":
        raise ValueError("Cannot emit HA event for PRIVATE_QUARANTINE transaction")
    cleaned = dict(payload)
    for k, v in cleaned.items():
        if (
            k.endswith("_cents")
            and v is not None
            and (isinstance(v, bool) or not isinstance(v, int))
        ):
            raise ValueError(f"Monetary field {k!r} in HA event must be integer cents, got {v!r}")
    cleaned.setdefault("timestamp_utc", datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    return cleaned


class DomainEventBus(DomainEventBusProtocol):
    """Implements DomainEventBusProtocol bridging HA Core events, MQTT, and Actionable Push."""

    def __init__(
        self,
        *,
        core_client: HaCoreClient,
        mqtt_bridge: MqttDiscoveryBridge | None = None,
        push_service: ActionablePushService | None = None,
    ) -> None:
        self.core_client = core_client
        self.mqtt_bridge = mqtt_bridge
        self.push_service = push_service
        self.emitted_events: list[tuple[str, dict[str, Any]]] = []

    async def emit_ha_event(self, event_type: str, payload: dict[str, Any]) -> None:
        validated = _validate_event_payload(event_type, payload)
        self.emitted_events.append((event_type, validated))
        if len(self.emitted_events) > 500:
            self.emitted_events = self.emitted_events[-500:]
        try:
            await self.core_client.fire_event(event_type, validated)
        except Exception as exc:
            logger.warning("Failed to fire HA event %s: %s", event_type, exc)

    async def publish_mqtt_state(
        self,
        scope: str,
        metric: str,
        state: Any,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        if self.mqtt_bridge is None:
            return
        await self.mqtt_bridge.publish_state(scope, metric, state, attributes)

    async def enqueue_actionable_notification(
        self,
        resident_id: str,
        domain: str,
        entity_id: str,
        title: str,
        message: str,
        actions: list[dict[str, Any]],
        notify_service: str | None = None,
    ) -> str | None:
        if self.push_service is None:
            return None
        return await self.push_service.dispatch_notification(
            resident_id=resident_id,
            domain=domain,
            entity_id=entity_id,
            title=title,
            message=message,
            actions=actions,
            notify_service=notify_service,
        )
