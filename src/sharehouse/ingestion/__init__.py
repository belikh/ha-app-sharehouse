"""Email ingestion, 4-stage bill parsing pipeline, and fail-closed PII gateway."""

from __future__ import annotations

import logging
from typing import Any

from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.ingestion.pipeline import IngestionService
from sharehouse.ingestion.retention import purge_expired_attachments

logger = logging.getLogger(__name__)


def register_services(registry: ServiceRegistry, options: RuntimeOptions) -> None:
    """Register IngestionService, scheduler callbacks in registry.extra, and jobs if ready."""
    service = IngestionService(registry, options)
    registry.ingestion = service

    async def _email_poll_callback() -> None:
        with registry.db.raw_connection() as conn:
            rows = conn.execute("SELECT id FROM email_accounts WHERE status = 'ACTIVE';").fetchall()
            for row in rows:
                acc_id = str(row["id"])
                try:
                    await service.sync_email_account(conn, acc_id)
                except Exception:
                    logger.exception("Scheduled email sync failed for account %s", acc_id)

    def _attachment_purge_callback() -> int:
        with registry.db.raw_connection() as conn:
            return purge_expired_attachments(
                conn,
                options.resolved_attachments_dir,
                audit=registry.audit,
            )

    registry.extra["email_poll_callback"] = _email_poll_callback
    registry.extra["attachment_purge_callback"] = _attachment_purge_callback

    if registry.job_registry is not None:
        registry.job_registry.register_interval_job(
            "email_poll",
            _email_poll_callback,
            minutes=5,
        )
        registry.job_registry.register_cron_job(
            "attachment_ttl_purge",
            _attachment_purge_callback,
            hour=3,
            minute=0,
        )


def _unused_typing_anchor(_v: Any = None) -> None:
    return None


__all__ = ["IngestionService", "register_services"]
