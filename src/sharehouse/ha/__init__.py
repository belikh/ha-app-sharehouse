"""Home Assistant Core REST/WS, Events, Actionable Push, MQTT Discovery & APScheduler bridge."""

from __future__ import annotations

from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.ha.actionable_push import ActionablePushService, ActionQueue
from sharehouse.ha.core_client import HaCoreClient
from sharehouse.ha.events import DomainEventBus
from sharehouse.ha.mqtt_discovery import MqttDiscoveryBridge
from sharehouse.ha.scheduler import JobRegistry, register_default_jobs

__all__ = [
    "ActionQueue",
    "ActionablePushService",
    "DomainEventBus",
    "HaCoreClient",
    "JobRegistry",
    "MqttDiscoveryBridge",
    "register_services",
]


def register_services(registry: ServiceRegistry, options: RuntimeOptions) -> None:
    """Register HA Core client, event bus, action queue, MQTT bridge, and APScheduler jobs."""
    core_client = HaCoreClient(options)
    action_queue = ActionQueue()
    push_service = ActionablePushService(
        db=registry.db,
        core_client=core_client,
        action_queue=action_queue,
        audit=registry.audit,
    )
    mqtt_bridge = MqttDiscoveryBridge(
        options=options,
        db=registry.db,
        core_client=core_client,
    )
    event_bus = DomainEventBus(
        core_client=core_client,
        mqtt_bridge=mqtt_bridge,
        push_service=push_service,
    )
    job_registry = JobRegistry(options)
    register_default_jobs(job_registry, registry)

    registry.event_bus = event_bus
    registry.job_registry = job_registry
    registry.action_queue = action_queue

    registry.extra["core_client"] = core_client
    registry.extra["push_service"] = push_service
    registry.extra["mqtt_bridge"] = mqtt_bridge

    async def _startup() -> None:
        job_registry.start()
        if options.mqtt_discovery_enabled:
            await mqtt_bridge.start()
        if options.core_integration_enabled and options.supervisor_token:
            try:
                token = registry.vault.get_or_create_system_secret(
                    secret_id="sys_core_integration_token",
                    category="core_integration",
                    label="Phase 2 HACS Companion Integration Token",
                    num_bytes=32,
                ).hex()
                await core_client.announce_discovery(
                    {
                        "host": "d49a5b82-sharehouse",
                        "port": options.core_integration_port,
                        "base_url": f"http://d49a5b82-sharehouse:{options.core_integration_port}",
                        "bearer_token": token,
                    }
                )
            except Exception:
                pass

    async def _shutdown() -> None:
        mqtt_bridge.stop()
        job_registry.shutdown()

    startup_hooks = registry.extra.setdefault("startup_hooks", [])
    shutdown_hooks = registry.extra.setdefault("shutdown_hooks", [])
    startup_hooks.append(_startup)
    shutdown_hooks.append(_shutdown)
