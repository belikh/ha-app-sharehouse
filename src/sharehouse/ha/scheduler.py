"""APScheduler JobRegistry wrapping options.timezone and default ShareHouse background jobs."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from sharehouse.config import RuntimeOptions
from sharehouse.contracts import JobRegistryProtocol
from sharehouse.db.engine import begin_immediate
from sharehouse.security.rbac import maybe_auto_deactivate_former_tenant

if TYPE_CHECKING:
    from sharehouse.contracts import ServiceRegistry

logger = logging.getLogger(__name__)


class JobRegistry(JobRegistryProtocol):
    """Implements JobRegistryProtocol using APScheduler AsyncIOScheduler."""

    def __init__(self, options: RuntimeOptions) -> None:
        self.options = options
        self.scheduler = AsyncIOScheduler(timezone=options.zoneinfo)
        self._funcs: dict[str, Callable[..., Any]] = {}
        self._started: bool = False

    def register_interval_job(
        self,
        job_id: str,
        func: Callable[..., Any],
        minutes: int,
        **kwargs: Any,
    ) -> None:
        self._funcs[job_id] = func
        self.scheduler.add_job(
            func,
            trigger=IntervalTrigger(minutes=minutes, timezone=self.options.zoneinfo),
            id=job_id,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            **kwargs,
        )

    def register_cron_job(
        self,
        job_id: str,
        func: Callable[..., Any],
        hour: int,
        minute: int,
        **kwargs: Any,
    ) -> None:
        day_of_week = kwargs.pop("day_of_week", None)
        self._funcs[job_id] = func
        self.scheduler.add_job(
            func,
            trigger=CronTrigger(
                hour=hour,
                minute=minute,
                day_of_week=day_of_week,
                timezone=self.options.zoneinfo,
            ),
            id=job_id,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            **kwargs,
        )

    async def trigger_job_now(self, job_id: str) -> None:
        func = self._funcs.get(job_id)
        if func is None:
            raise KeyError(f"Unknown scheduled job: {job_id!r}")
        res = func()
        if inspect.isawaitable(res):
            await res

    def list_jobs(self) -> list[str]:
        return sorted(self._funcs.keys())

    def start(self) -> None:
        if not self._started:
            self.scheduler.start()
            self._started = True

    def shutdown(self) -> None:
        if self._started:
            self.scheduler.shutdown(wait=False)
            self._started = False


async def _run_bill_due_reminders(registry: ServiceRegistry) -> int:
    """Emit sharehouse_bill_due for APPROVED/PARTIALLY_PAID bills at T-3d, T-0d, or overdue."""
    emitted = 0
    now_date = datetime.now(registry.options.zoneinfo).date()
    with registry.db.raw_connection() as conn:
        bills = conn.execute(
            """
            SELECT id, vendor_name, due_date, currency, status
            FROM bills
            WHERE status IN ('APPROVED', 'PARTIALLY_PAID') AND due_date IS NOT NULL;
            """
        ).fetchall()
        for b in bills:
            try:
                due_d = datetime.strptime(str(b["due_date"]), "%Y-%m-%d").date()
            except ValueError:
                continue
            days_until = (due_d - now_date).days
            if days_until not in {3, 0} and days_until >= 0:
                continue
            splits = conn.execute(
                """
                SELECT resident_id, share_cents, paid_cents
                FROM bill_splits
                WHERE bill_id = ? AND target_type = 'RESIDENT' AND status IN ('OPEN', 'PARTIALLY_PAID');
                """,
                (str(b["id"]),),
            ).fetchall()
            unpaid_ids: list[str] = []
            remaining_cents = 0
            for s in splits:
                rem = max(0, int(s["share_cents"]) - int(s["paid_cents"]))
                if rem > 0 and s["resident_id"]:
                    unpaid_ids.append(str(s["resident_id"]))
                    remaining_cents += rem
            if remaining_cents <= 0:
                continue
            if registry.event_bus is not None:
                await registry.event_bus.emit_ha_event(
                    "sharehouse_bill_due",
                    {
                        "bill_id": str(b["id"]),
                        "vendor_name": str(b["vendor_name"]),
                        "due_date": str(b["due_date"]),
                        "days_until_due": days_until,
                        "unpaid_resident_ids": unpaid_ids,
                        "remaining_cents": remaining_cents,
                        "unpaid_amount_cents": remaining_cents,
                        "currency": str(b["currency"]),
                        "status": str(b["status"]),
                    },
                )
                emitted += 1
    return emitted


async def _run_chore_due_reminders(registry: ServiceRegistry) -> int:
    """Advance SCHEDULED/SNOOZED chores -> DUE (emitting sharehouse_chore_due) and OVERDUE_GENTLE."""
    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    due_events: list[dict[str, Any]] = []

    with registry.db.raw_connection() as conn, begin_immediate(conn):
        # Promote SCHEDULED -> DUE when due_at <= now, and SNOOZED -> DUE when snoozed_until <= now
        rows = conn.execute(
            """
            SELECT ca.id, ca.chore_id, ca.assigned_resident_id, ca.due_at, ca.snoozed_until,
                   ca.effort_points_snapshot, ca.status, c.name AS chore_name, c.grace_hours
            FROM chore_assignments ca
            JOIN chores c ON c.id = ca.chore_id
            WHERE ca.status IN ('SCHEDULED', 'SNOOZED', 'DUE');
            """
        ).fetchall()
        for r in rows:
            status = str(r["status"])
            due_str = str(r["due_at"])
            due_dt = datetime.fromisoformat(due_str.replace("Z", "+00:00"))
            if due_dt.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=UTC)

            if status == "SCHEDULED" and due_dt <= now:
                conn.execute(
                    "UPDATE chore_assignments SET status = 'DUE', updated_at = ? WHERE id = ?;",
                    (now_iso, str(r["id"])),
                )
                due_events.append(
                    {
                        "chore_id": str(r["chore_id"]),
                        "occurrence_id": str(r["id"]),
                        "chore_name": str(r["chore_name"]),
                        "assigned_resident_id": r["assigned_resident_id"],
                        "due_at": due_str,
                        "effort_points": int(r["effort_points_snapshot"]),
                    }
                )
            elif status == "SNOOZED":
                snooze_str = r["snoozed_until"] or due_str
                snooze_dt = datetime.fromisoformat(str(snooze_str).replace("Z", "+00:00"))
                if snooze_dt.tzinfo is None:
                    snooze_dt = snooze_dt.replace(tzinfo=UTC)
                if snooze_dt <= now:
                    conn.execute(
                        "UPDATE chore_assignments SET status = 'DUE', snoozed_until = NULL, updated_at = ? WHERE id = ?;",
                        (now_iso, str(r["id"])),
                    )
                    due_events.append(
                        {
                            "chore_id": str(r["chore_id"]),
                            "occurrence_id": str(r["id"]),
                            "chore_name": str(r["chore_name"]),
                            "assigned_resident_id": r["assigned_resident_id"],
                            "due_at": due_str,
                            "effort_points": int(r["effort_points_snapshot"]),
                        }
                    )
            elif status == "DUE":
                grace = int(r["grace_hours"])
                if now >= due_dt + timedelta(hours=grace):
                    conn.execute(
                        "UPDATE chore_assignments SET status = 'OVERDUE_GENTLE', updated_at = ? WHERE id = ?;",
                        (now_iso, str(r["id"])),
                    )

    if registry.event_bus is not None:
        for ev in due_events:
            await registry.event_bus.emit_ha_event("sharehouse_chore_due", ev)
    return len(due_events)


async def _run_former_tenant_deactivation(registry: ServiceRegistry) -> int:
    deactivated = 0
    balances: dict[str, int] = {}
    if registry.ledger is not None:
        with registry.db.raw_connection() as read_conn:
            balances = registry.ledger.get_resident_balances(read_conn)
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        rows = conn.execute(
            "SELECT id FROM residents WHERE role = 'former_tenant' AND is_active = 1;"
        ).fetchall()
        for r in rows:
            rid = str(r["id"])
            bal = balances.get(rid, 0)
            if maybe_auto_deactivate_former_tenant(conn, rid, bal):
                deactivated += 1
    return deactivated


def register_default_jobs(job_registry: JobRegistry, registry: ServiceRegistry) -> None:
    """Register all standard ShareHouse scheduled jobs into JobRegistry."""

    async def _invoke_cb(*keys: str) -> None:
        for key in keys:
            cb = registry.extra.get(key)
            if callable(cb):
                res = cb()
                if inspect.isawaitable(res):
                    await res
                return

    async def _email_poll_job() -> None:
        await _invoke_cb("email_poll_callback", "email_poll_fn")

    async def _bank_poll_job() -> None:
        await _invoke_cb("bank_poll_callback", "bank_poll_fn")

    async def _cdr_watchdog_job() -> None:
        await _invoke_cb("cdr_watchdog_callback", "cdr_watchdog_fn")

    async def _attachment_ttl_purge_job() -> None:
        await _invoke_cb("attachment_purge_callback", "retention_purger")

    async def _recurring_bills_job() -> None:
        await _invoke_cb("recurring_bills_callback", "recurring_runner")

    async def _weekly_digest_job() -> None:
        from sharehouse.ops.digest_mailer import send_weekly_digests

        with registry.db.raw_connection() as conn:
            await send_weekly_digests(conn, options=registry.options, vault=registry.vault)

    async def _bill_due_job() -> None:
        await _run_bill_due_reminders(registry)

    async def _chore_due_job() -> None:
        await _run_chore_due_reminders(registry)

    async def _former_tenant_job() -> None:
        await _run_former_tenant_deactivation(registry)

    async def _calendar_inbound_sync_job() -> None:
        from sharehouse.ops.calendar_ics import sync_inbound_ha_calendar

        core_client = registry.extra.get("core_client")
        if core_client is not None:
            with registry.db.raw_connection() as conn:
                await sync_inbound_ha_calendar(conn, core_client=core_client)

    async def _bank_import_watch_job() -> None:
        await _invoke_cb("bank_import_watch_callback", "bank_watch_scan_fn")

    job_registry.register_interval_job("email_poll", _email_poll_job, minutes=5)
    job_registry.register_interval_job("bank_poll", _bank_poll_job, minutes=10)
    job_registry.register_cron_job("cdr_consent_watchdog", _cdr_watchdog_job, hour=9, minute=0)
    job_registry.register_cron_job("bill_due_reminders", _bill_due_job, hour=9, minute=5)
    job_registry.register_interval_job("chore_due_reminders", _chore_due_job, minutes=30)
    job_registry.register_cron_job(
        "attachment_ttl_purge", _attachment_ttl_purge_job, hour=3, minute=0
    )
    job_registry.register_cron_job(
        "recurring_bills_runner", _recurring_bills_job, hour=0, minute=15
    )
    job_registry.register_cron_job(
        "weekly_email_digest", _weekly_digest_job, hour=18, minute=0, day_of_week="sun"
    )
    job_registry.register_interval_job(
        "ha_calendar_inbound_sync", _calendar_inbound_sync_job, minutes=15
    )
    job_registry.register_cron_job(
        "former_tenant_deactivation_check", _former_tenant_job, hour=4, minute=0
    )
    if registry.options.bank_import_watch_enabled:
        job_registry.register_interval_job("bank_import_watch", _bank_import_watch_job, minutes=1)
