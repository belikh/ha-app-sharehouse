"""Australian Banking Bus, Adapters, Quarantine & Reconciliation domain package."""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sharehouse.banking.bus import ingest_bank_events
from sharehouse.banking.cdr_bridges import check_cdr_consent_watchdog
from sharehouse.banking.file_importers import scan_bank_import_watch_folder
from sharehouse.banking.up_api import UpBankAdapter
from sharehouse.db.engine import begin_immediate
from sharehouse.security.vault import VaultLockedError, VaultNotFoundError

if TYPE_CHECKING:
    from sharehouse.config import RuntimeOptions
    from sharehouse.contracts import ServiceRegistry

logger = logging.getLogger(__name__)


def register_services(registry: ServiceRegistry, options: RuntimeOptions) -> None:
    """Populate scheduler callbacks for bank polling, watch-folder scans & CDR watchdog."""

    def _run_watch_folder_scan() -> None:
        with registry.db.raw_connection() as conn, begin_immediate(conn):
            scan_bank_import_watch_folder(conn, options.bank_imports_dir)

    def _run_cdr_watchdog() -> None:
        with registry.db.raw_connection() as conn, begin_immediate(conn):
            check_cdr_consent_watchdog(conn, registry=registry)

    async def _run_bank_poll() -> None:
        vault = registry.vault
        if vault is None:
            return
        with registry.db.raw_connection() as conn:
            conn_rows = conn.execute(
                """
                SELECT id, source_adapter, vault_secret_id
                FROM bank_connections
                WHERE status != 'DISCONNECTED'
                  AND sync_mode = 'POLL'
                  AND source_adapter = 'up_api'
                  AND vault_secret_id IS NOT NULL;
                """
            ).fetchall()

        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for crow in conn_rows:
            conn_id = str(crow["id"])
            try:
                pat = vault.get_secret_plaintext(str(crow["vault_secret_id"]))
            except (VaultLockedError, VaultNotFoundError):
                continue
            with registry.db.raw_connection() as conn:
                acct_rows = conn.execute(
                    "SELECT id, external_account_id FROM bank_accounts WHERE bank_connection_id = ? AND is_active = 1;",
                    (conn_id,),
                ).fetchall()
            up = UpBankAdapter(
                pat_token=pat,
                http_client=registry.extra.get("up_http_client"),
            )
            all_events: list[dict[str, Any]] = []
            for acct in acct_rows:
                ext_id = acct["external_account_id"] or str(acct["id"])
                up._bound_external_account_id = str(ext_id)
                with contextlib.suppress(Exception):
                    evs, _ = await up.fetch_transactions(str(acct["id"]))
                    all_events.extend(evs)
            with registry.db.raw_connection() as conn, begin_immediate(conn):
                if all_events:
                    ingest_bank_events(conn, all_events, registry=registry)
                conn.execute(
                    "UPDATE bank_connections SET last_sync_at = ?, updated_at = ? WHERE id = ?;",
                    (now_iso, now_iso, conn_id),
                )

    # Canonical callbacks consumed by sharehouse.ha.scheduler.register_default_jobs
    registry.extra["bank_import_watch_callback"] = _run_watch_folder_scan
    registry.extra["cdr_watchdog_callback"] = _run_cdr_watchdog
    registry.extra["bank_poll_callback"] = _run_bank_poll
    # Legacy aliases preserved for internal callers/tests
    registry.extra["bank_watch_scan_fn"] = _run_watch_folder_scan
    registry.extra["cdr_watchdog_fn"] = _run_cdr_watchdog
