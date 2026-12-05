"""Wave-1 typed Protocols and ServiceRegistry for cross-domain M2-M5 integration."""

from __future__ import annotations

import asyncio
import importlib
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from sharehouse.config import RuntimeOptions
    from sharehouse.db.engine import DatabaseManager
    from sharehouse.security.audit import AuditLogger
    from sharehouse.security.vault import SecretVault

logger = logging.getLogger(__name__)


@runtime_checkable
class LedgerServiceProtocol(Protocol):
    """Protocol for double-entry ledger mutations and balance queries (M2)."""

    def post_bill_approval(
        self,
        conn: sqlite3.Connection,
        bill_id: str,
        actor_user_id: str,
        auth_channel: str,
    ) -> str: ...

    def reverse_and_replace_bill(
        self,
        conn: sqlite3.Connection,
        old_bill_id: str,
        new_bill_id: str,
        actor_user_id: str,
        auth_channel: str,
    ) -> tuple[str, str]: ...

    def post_payment_inflow(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str = "default",
        resident_id: str,
        amount_cents: int,
        currency: str,
        effective_date: str,
        actor_user_id: str,
        auth_channel: str,
        bank_account_id: str | None = None,
        bank_tx_event_id: str | None = None,
        bill_id: str | None = None,
        memo: str = "",
        idempotency_key: str | None = None,
    ) -> str: ...

    def post_vendor_payment(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str = "default",
        vendor_id: str,
        bill_id: str,
        amount_cents: int,
        currency: str,
        effective_date: str,
        actor_user_id: str,
        auth_channel: str,
        bank_account_id: str | None = None,
        bank_tx_event_id: str | None = None,
        memo: str = "",
        idempotency_key: str | None = None,
    ) -> str: ...

    def post_consumable_purchase(
        self,
        conn: sqlite3.Connection,
        *,
        house_id: str = "default",
        consumable_id: str,
        bought_by_resident_id: str,
        amount_cents: int,
        currency: str,
        funding_source: str,
        effective_date: str,
        actor_user_id: str,
        auth_channel: str,
        participant_resident_ids: list[str] | None = None,
        memo: str = "",
        idempotency_key: str | None = None,
    ) -> str: ...

    def get_resident_balances(
        self,
        conn: sqlite3.Connection,
        house_id: str = "default",
    ) -> dict[str, int]: ...


@runtime_checkable
class IngestionServiceProtocol(Protocol):
    """Protocol for bill PDF/email ingestion and unlocking (M3)."""

    async def ingest_uploaded_bill(
        self,
        conn: sqlite3.Connection,
        raw_bytes: bytes,
        filename: str,
        content_type: str,
        actor_resident_id: str,
        category: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]: ...

    async def unlock_bill_pdf(
        self,
        conn: sqlite3.Connection,
        bill_id: str,
        password: str,
        save_to_vault: bool,
        actor_resident_id: str,
    ) -> dict[str, Any]: ...

    async def ocr_remaining_pages(
        self,
        conn: sqlite3.Connection,
        bill_id: str,
        actor_resident_id: str,
    ) -> dict[str, Any]: ...

    async def ingest_raw_email(
        self,
        conn: sqlite3.Connection,
        email_account_id: str | None,
        mailbox: str,
        uidvalidity: int,
        uid: int,
        raw_mime: bytes,
    ) -> dict[str, Any]: ...


@runtime_checkable
class PdfRendererProtocol(Protocol):
    """Protocol for ReportLab archival PDF generation (M2/M5)."""

    async def render_settlement_pdf(self, settlement_data: dict[str, Any]) -> bytes: ...

    async def render_maintenance_packet_pdf(self, ticket_data: dict[str, Any]) -> bytes: ...

    async def render_onboarding_pack_pdf(self, pack_data: dict[str, Any]) -> bytes: ...


@runtime_checkable
class DomainEventBusProtocol(Protocol):
    """Protocol for HA Core custom events, MQTT state publishing, and actionable push (M5)."""

    async def emit_ha_event(self, event_type: str, payload: dict[str, Any]) -> None: ...

    async def publish_mqtt_state(
        self,
        scope: str,
        metric: str,
        state: Any,
        attributes: dict[str, Any] | None = None,
    ) -> None: ...

    async def enqueue_actionable_notification(
        self,
        resident_id: str,
        domain: str,
        entity_id: str,
        title: str,
        message: str,
        actions: list[dict[str, Any]],
        notify_service: str | None = None,
    ) -> str | None: ...


@runtime_checkable
class JobRegistryProtocol(Protocol):
    """Protocol for APScheduler background job registration (M5)."""

    def register_interval_job(
        self,
        job_id: str,
        func: Callable[..., Any],
        minutes: int,
        **kwargs: Any,
    ) -> None: ...

    def register_cron_job(
        self,
        job_id: str,
        func: Callable[..., Any],
        hour: int,
        minute: int,
        **kwargs: Any,
    ) -> None: ...

    async def trigger_job_now(self, job_id: str) -> None: ...


@runtime_checkable
class ActionQueueProtocol(Protocol):
    """Protocol for iOS#6266 / Kiosk pending confirmation queue (M5)."""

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
    ) -> str: ...

    def resolve_pending_action(
        self,
        conn: sqlite3.Connection,
        action_id: str,
        resident_id: str,
        chosen_action: str,
    ) -> dict[str, Any]: ...


@dataclass
class ServiceRegistry:
    """Shared application service registry bound to FastAPI app.state.services."""

    options: RuntimeOptions
    db: DatabaseManager
    vault: SecretVault
    audit: AuditLogger
    ocr_pdf_semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))
    ledger: LedgerServiceProtocol | None = None
    ingestion: IngestionServiceProtocol | None = None
    pdf_renderer: PdfRendererProtocol | None = None
    event_bus: DomainEventBusProtocol | None = None
    job_registry: JobRegistryProtocol | None = None
    action_queue: ActionQueueProtocol | None = None
    extra: dict[str, Any] = field(default_factory=dict)


DOMAIN_PACKAGES: tuple[str, ...] = (
    "sharehouse.ledger",
    "sharehouse.ingestion",
    "sharehouse.banking",
    "sharehouse.ops",
    "sharehouse.ha",
)


def discover_and_register_services(
    registry: ServiceRegistry,
    options: RuntimeOptions,
) -> list[str]:
    """Import present domain packages and invoke register_services(registry, options)."""
    registered: list[str] = []
    for pkg_name in DOMAIN_PACKAGES:
        try:
            mod = importlib.import_module(pkg_name)
        except ModuleNotFoundError as exc:
            if exc.name == pkg_name or (exc.name and pkg_name.startswith(exc.name)):
                logger.debug("Optional domain package not installed yet: %s", pkg_name)
                continue
            raise
        register_fn = getattr(mod, "register_services", None)
        if callable(register_fn):
            register_fn(registry, options)
            registered.append(pkg_name)
    return registered
