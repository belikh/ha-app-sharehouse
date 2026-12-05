"""Tier 1 IMAP/TLS client using stdlib imaplib via asyncio.to_thread (no GPL aioimaplib)."""

from __future__ import annotations

import asyncio
import contextlib
import email
import imaplib
import logging
import re
import socket
import sqlite3
import ssl
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sharehouse.db.engine import begin_immediate
from sharehouse.ingestion.triage import compute_message_dedup_key
from sharehouse.security.audit import AuditLogger

logger = logging.getLogger(__name__)

_UIDVALIDITY_RE = re.compile(rb"UIDVALIDITY\s+(\d+)", re.IGNORECASE)
_RFC822_SIZE_RE = re.compile(rb"RFC822\.SIZE\s+(\d+)", re.IGNORECASE)
_INTERNALDATE_RE = re.compile(rb'INTERNALDATE\s+"([^"]+)"', re.IGNORECASE)
_IDLE_INTERVAL_SECONDS = 14 * 60  # < 29 min RFC 2177 ceiling and residential NAT timeouts


@dataclass(frozen=True)
class ImapWatermark:
    email_account_id: str
    mailbox: str
    uidvalidity: int
    last_uid: int
    last_synced_at: str


@dataclass(frozen=True)
class HeaderMeta:
    uid: int
    message_id: str | None
    internaldate: str
    from_hdr: str
    subject: str
    rfc822_size: int


def get_imap_watermark(
    conn: sqlite3.Connection,
    email_account_id: str,
    mailbox: str,
) -> ImapWatermark | None:
    row = conn.execute(
        """
        SELECT email_account_id, mailbox, uidvalidity, last_uid, last_synced_at
        FROM imap_watermarks
        WHERE email_account_id = ? AND mailbox = ?;
        """,
        (email_account_id, mailbox),
    ).fetchone()
    if row is None:
        return None
    return ImapWatermark(
        email_account_id=str(row["email_account_id"]),
        mailbox=str(row["mailbox"]),
        uidvalidity=int(row["uidvalidity"]),
        last_uid=int(row["last_uid"]),
        last_synced_at=str(row["last_synced_at"]),
    )


def upsert_imap_watermark(
    conn: sqlite3.Connection,
    email_account_id: str,
    mailbox: str,
    uidvalidity: int,
    last_uid: int,
) -> None:
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO imap_watermarks (
                email_account_id, mailbox, uidvalidity, last_uid, last_synced_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(email_account_id, mailbox) DO UPDATE SET
                uidvalidity = excluded.uidvalidity,
                last_uid = excluded.last_uid,
                last_synced_at = excluded.last_synced_at;
            """,
            (email_account_id, mailbox, uidvalidity, last_uid, now_iso),
        )


def message_dedup_exists(
    conn: sqlite3.Connection,
    email_account_id: str,
    dedup_hash: str,
) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM ingested_emails
        WHERE email_account_id = ? AND message_dedup_hash = ?
        LIMIT 1;
        """,
        (email_account_id, dedup_hash),
    ).fetchone()
    return row is not None


class ImapClientSession:
    """Thin synchronous wrapper over stdlib imaplib.IMAP4_SSL / IMAP4."""

    def __init__(
        self,
        host: str,
        port: int = 993,
        *,
        use_tls: bool = True,
        timeout: float = 30.0,
    ) -> None:
        self.host = host
        self.port = port
        self.use_tls = use_tls
        self.timeout = timeout
        self._conn: imaplib.IMAP4 | None = None

    def connect_and_login(self, username: str, password: str) -> None:
        if self.use_tls:
            ctx = ssl.create_default_context()
            self._conn = imaplib.IMAP4_SSL(
                self.host,
                self.port,
                ssl_context=ctx,
                timeout=self.timeout,
            )
        else:
            self._conn = imaplib.IMAP4(self.host, self.port, timeout=self.timeout)
        self._apply_tcp_keepalive()
        typ, data = self._conn.login(username, password)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"IMAP login failed: {data!r}")

    def _apply_tcp_keepalive(self) -> None:
        if self._conn is None or self._conn.sock is None:
            return
        sock = self._conn.sock
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 30)
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except OSError:
            pass

    def select_mailbox(self, mailbox: str, *, readonly: bool = True) -> int:
        assert self._conn is not None
        typ, _ = self._conn.select(mailbox, readonly=readonly)
        if typ != "OK":
            raise imaplib.IMAP4.error(f"Failed to select mailbox {mailbox!r}")
        uidval_resp = self._conn.response("UIDVALIDITY")
        if uidval_resp and uidval_resp[1] and uidval_resp[1][0]:
            raw_val = uidval_resp[1][0]
            if isinstance(raw_val, bytes):
                return int(raw_val.decode("ascii"))
            return int(str(raw_val))
        # Fallback: STATUS command
        st_typ, st_data = self._conn.status(mailbox, "(UIDVALIDITY)")
        if st_typ == "OK" and st_data and isinstance(st_data[0], bytes):
            m = _UIDVALIDITY_RE.search(st_data[0])
            if m:
                return int(m.group(1))
        return 0

    def uid_search(self, criteria: str) -> list[int]:
        assert self._conn is not None
        typ, data = self._conn.uid("SEARCH", "", criteria)
        if typ != "OK" or not data or not data[0]:
            return []
        raw_line = data[0]
        text = (
            raw_line.decode("ascii", errors="ignore")
            if isinstance(raw_line, bytes)
            else str(raw_line)
        )
        return sorted(int(tok) for tok in text.split() if tok.isdigit())

    def uid_fetch_headers(self, uids: list[int]) -> list[HeaderMeta]:
        assert self._conn is not None
        if not uids:
            return []
        uid_set = ",".join(str(u) for u in uids)
        typ, data = self._conn.uid(
            "FETCH",
            uid_set,
            "(INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT)])",
        )
        if typ != "OK" or not data:
            return []
        metas: list[HeaderMeta] = []
        for item in data:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            envelope_bytes = item[0] if isinstance(item[0], bytes) else b""
            header_bytes = item[1] if isinstance(item[1], bytes) else b""
            uid_m = re.search(rb"\bUID\s+(\d+)", envelope_bytes, re.IGNORECASE)
            if not uid_m:
                continue
            uid = int(uid_m.group(1))
            size_m = _RFC822_SIZE_RE.search(envelope_bytes)
            rfc822_size = int(size_m.group(1)) if size_m else 0
            idate_m = _INTERNALDATE_RE.search(envelope_bytes)
            internaldate = idate_m.group(1).decode("utf-8", errors="ignore") if idate_m else ""
            msg = email.message_from_bytes(header_bytes)
            metas.append(
                HeaderMeta(
                    uid=uid,
                    message_id=msg.get("Message-ID"),
                    internaldate=internaldate,
                    from_hdr=str(msg.get("From") or ""),
                    subject=str(msg.get("Subject") or ""),
                    rfc822_size=rfc822_size,
                )
            )
        return sorted(metas, key=lambda m: m.uid)

    def uid_fetch_rfc822_peek(self, uid: int) -> bytes:
        assert self._conn is not None
        typ, data = self._conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
        if typ != "OK" or not data:
            raise imaplib.IMAP4.error(f"UID FETCH failed for UID {uid}")
        for item in data:
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
                return item[1]
        raise imaplib.IMAP4.error(f"Empty RFC822 payload for UID {uid}")

    def close_logout(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.logout()
            self._conn = None


async def sync_imap_mailbox(
    conn: sqlite3.Connection,
    *,
    email_account_id: str,
    mailbox: str,
    client: ImapClientSession,
    ingest_callback: Callable[[str, int, int, bytes], Awaitable[dict[str, Any]]],
    audit: AuditLogger | None = None,
) -> dict[str, int]:
    """RFC 9051 / RFC 4549 watermark-safe incremental IMAP sync via asyncio.to_thread."""
    state = get_imap_watermark(conn, email_account_id, mailbox)
    server_uidvalidity = await asyncio.to_thread(client.select_mailbox, mailbox, readonly=True)

    if state is not None and server_uidvalidity == state.uidvalidity:
        # Guard IMAP N:* quirk: UID SEARCH N:* always returns highest UID even if < N
        candidate_uids = await asyncio.to_thread(client.uid_search, f"UID {state.last_uid + 1}:*")
        new_uids = sorted(uid for uid in candidate_uids if uid > state.last_uid)
        max_seen_uid = max(new_uids, default=state.last_uid)
        committed_uid = state.last_uid
    else:
        if state is not None and audit is not None:
            audit.log_event(
                conn,
                actor_ha_user_id=None,
                actor_resident_id=None,
                actor_display_name="imap_sync",
                auth_channel="system_scheduler",
                action="IMAP_UIDVALIDITY_CHANGED",
                entity_type="email_account",
                entity_id=email_account_id,
                diff={
                    "mailbox": mailbox,
                    "old_uidvalidity": state.uidvalidity,
                    "new_uidvalidity": server_uidvalidity,
                },
            )
        all_uids = await asyncio.to_thread(client.uid_search, "ALL")
        max_seen_uid = max(all_uids, default=0)
        new_uids = []
        for idx in range(0, len(all_uids), 100):
            batch = all_uids[idx : idx + 100]
            metas = await asyncio.to_thread(client.uid_fetch_headers, batch)
            for meta in metas:
                dedup_hash = compute_message_dedup_key(
                    mailbox,
                    meta.message_id,
                    internaldate=meta.internaldate,
                    from_hdr=meta.from_hdr,
                    subject=meta.subject,
                    rfc822_size=meta.rfc822_size,
                )
                if not message_dedup_exists(conn, email_account_id, dedup_hash):
                    new_uids.append(meta.uid)
        committed_uid = (
            max_seen_uid
            if not new_uids
            else max((u for u in all_uids if u < new_uids[0]), default=0)
        )

    fetched = 0
    bills_created = 0
    bank_alerts_created = 0

    for uid in new_uids:
        raw_mime = await asyncio.to_thread(client.uid_fetch_rfc822_peek, uid)
        res = await ingest_callback(mailbox, server_uidvalidity, uid, raw_mime)
        fetched += 1
        if res.get("bill_created"):
            bills_created += 1
        if res.get("bank_alert_created"):
            bank_alerts_created += 1
        committed_uid = max(committed_uid, uid)
        upsert_imap_watermark(conn, email_account_id, mailbox, server_uidvalidity, committed_uid)

    upsert_imap_watermark(
        conn,
        email_account_id,
        mailbox,
        server_uidvalidity,
        max(committed_uid, max_seen_uid),
    )
    return {
        "messages_fetched": fetched,
        "bills_created": bills_created,
        "bank_alerts_created": bank_alerts_created,
    }


async def run_imap_idle_watchdog(
    *,
    stop_event: asyncio.Event,
    sync_fn: Callable[[], Awaitable[None]],
    idle_cycle_fn: Callable[[float], Awaitable[bool]],
    refresh_seconds: float = float(_IDLE_INTERVAL_SECONDS),
) -> None:
    """14-minute IDLE watchdog with jittered exponential backoff on drop/BYE."""
    backoff_schedule = (5.0, 15.0, 45.0, 180.0, 900.0)
    err_count = 0
    while not stop_event.is_set():
        try:
            await sync_fn()
            err_count = 0
            # Wait up to 14 minutes in IDLE; wake immediately on EXISTS or timeout to re-IDLE
            await idle_cycle_fn(refresh_seconds)
        except asyncio.CancelledError:
            raise
        except Exception:
            delay = backoff_schedule[min(err_count, len(backoff_schedule) - 1)]
            err_count += 1
            logger.warning("IMAP IDLE dropped; reconnecting in %.1fs", delay)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
