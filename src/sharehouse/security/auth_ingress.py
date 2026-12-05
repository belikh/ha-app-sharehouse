"""Listener A (:8099) HA Ingress auth middleware, X-Ingress-Path XSS defense & Core WS auth cache."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import websockets
from starlette.types import ASGIApp, Receive, Scope, Send

from sharehouse.security.vault import VaultLockedError

if TYPE_CHECKING:
    from sharehouse.config import RuntimeOptions
    from sharehouse.db.engine import DatabaseManager
    from sharehouse.security.audit import AuditLogger

logger = logging.getLogger(__name__)

# Strict \A...\Z fullmatch (prevents Python $ trailing-\n XSS bypass — CVE-2025-11360)
_INGRESS_PATH_RE = re.compile(r"\A/api/hassio_ingress/[A-Za-z0-9_-]{8,128}\Z")
_HEALTH_EXEMPT_PATHS = frozenset({"/api/health", "/api/v1/health"})


class InvalidIngressPathError(ValueError):
    """Raised when X-Ingress-Path fails strict regex validation."""


def validate_ingress_path(path: str) -> str:
    if not _INGRESS_PATH_RE.fullmatch(path):
        raise InvalidIngressPathError("Invalid X-Ingress-Path header")
    return path


def escape_ingress_html_attr(path: str) -> str:
    """Context-escape X-Ingress-Path for HTML attribute (<meta content=...>)."""
    return html.escape(path, quote=True)


def escape_ingress_json(data: Any) -> str:
    """Context-escape JSON for inline <script> / manifest.webmanifest."""
    raw = json.dumps(data, ensure_ascii=False)
    return raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


@dataclass(frozen=True)
class HaUserRecord:
    id: str
    name: str
    is_owner: bool
    is_admin: bool
    is_active: bool
    username: str | None = None


HaUsersFetcher = Callable[[], Awaitable[list[HaUserRecord]]]


async def _fetch_ha_users_via_ws(supervisor_url: str, supervisor_token: str) -> list[HaUserRecord]:
    ws_base = supervisor_url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
    ws_url = f"{ws_base}/core/websocket"
    async with websockets.connect(ws_url, open_timeout=5, close_timeout=2) as ws:
        _hello = json.loads(await ws.recv())
        await ws.send(json.dumps({"type": "auth", "access_token": supervisor_token}))
        auth_resp = json.loads(await ws.recv())
        if auth_resp.get("type") != "auth_ok":
            raise RuntimeError(f"HA Core WS auth failed: {auth_resp.get('type')}")
        await ws.send(json.dumps({"id": 1, "type": "config/auth/list"}))
        list_resp = json.loads(await ws.recv())
        if not list_resp.get("success"):
            raise RuntimeError("HA Core WS config/auth/list failed")
        result: list[HaUserRecord] = []
        for u in list_resp.get("result") or []:
            uid = str(u.get("id") or "")
            if not uid:
                continue
            result.append(
                HaUserRecord(
                    id=uid,
                    name=str(u.get("name") or ""),
                    is_owner=bool(u.get("is_owner", False)),
                    is_admin=bool(u.get("is_admin", False)),
                    is_active=bool(u.get("is_active", False)),
                    username=str(u["username"]) if u.get("username") else None,
                )
            )
        return result


class HaCoreAuthCache:
    """5-minute TTL cache for HA Core WS config/auth/list with refresh-on-miss & invalidation."""

    def __init__(
        self,
        *,
        supervisor_url: str = "http://supervisor",
        supervisor_token: str | None = None,
        ttl_seconds: float = 300.0,
        fetcher: HaUsersFetcher | None = None,
    ) -> None:
        self.supervisor_url = supervisor_url
        self.supervisor_token = supervisor_token
        self.ttl_seconds = ttl_seconds
        self._fetcher = fetcher
        self._users_by_id: dict[str, HaUserRecord] = {}
        self._seeded_mode: bool = False
        self._fetched_at: float = 0.0
        self._lock = asyncio.Lock()

    def set_fetcher(self, fetcher: HaUsersFetcher) -> None:
        self._fetcher = fetcher
        self._seeded_mode = False
        self._fetched_at = 0.0

    def seed_users(self, users: list[HaUserRecord]) -> None:
        """Test/bootstrap helper to populate cache directly."""
        self._users_by_id = {u.id: u for u in users}
        self._seeded_mode = True
        self._fetched_at = time.monotonic()

    def invalidate(self, ha_user_id: str | None = None) -> None:
        if ha_user_id is None:
            self._users_by_id.clear()
            self._fetched_at = 0.0
        else:
            self._users_by_id.pop(ha_user_id, None)
            self._fetched_at = 0.0

    async def _refresh_locked(self) -> None:
        if self._fetcher is not None:
            users = await self._fetcher()
        elif self._seeded_mode or not self.supervisor_token:
            users = list(self._users_by_id.values())
        else:
            users = await _fetch_ha_users_via_ws(self.supervisor_url, self.supervisor_token)
        self._users_by_id = {u.id: u for u in users}
        self._fetched_at = time.monotonic()

    async def list_users(self, *, force_refresh: bool = False) -> list[HaUserRecord]:
        async with self._lock:
            stale = (time.monotonic() - self._fetched_at) >= self.ttl_seconds
            if force_refresh or not self._users_by_id or stale:
                await self._refresh_locked()
            return list(self._users_by_id.values())

    async def get_user(
        self,
        ha_user_id: str,
        *,
        refresh_on_miss: bool = True,
        force_refresh: bool = False,
    ) -> HaUserRecord | None:
        async with self._lock:
            stale = (time.monotonic() - self._fetched_at) >= self.ttl_seconds
            if force_refresh or not self._users_by_id or stale:
                await self._refresh_locked()
            found = self._users_by_id.get(ha_user_id)
            if found is None and refresh_on_miss and not force_refresh:
                await self._refresh_locked()
                found = self._users_by_id.get(ha_user_id)
            return found

    async def find_by_username(
        self,
        username: str,
        *,
        force_refresh: bool = True,
    ) -> HaUserRecord | None:
        users = await self.list_users(force_refresh=force_refresh)
        uname_lower = username.strip().lower()
        for u in users:
            if u.username and u.username.lower() == uname_lower:
                return u
            if u.name and u.name.lower() == uname_lower:
                return u
        return None


async def _send_json_error(
    send: Send,
    status_code: int,
    error_code: str,
    message: str,
) -> None:
    body = json.dumps(
        {
            "error_code": error_code,
            "message": message,
            "details": None,
            "request_id": str(uuid.uuid4()),
        }
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"private, no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class IngressAuthMiddleware:
    """Pure ASGI middleware for Listener A (:8099) enforcing 172.30.32.2 + X-Remote-User-Id."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        options: RuntimeOptions,
        db: DatabaseManager,
        audit: AuditLogger,
    ) -> None:
        self.app = app
        self.options = options
        self.db = db
        self.audit = audit

    def _best_effort_audit(self, *, action: str, entity_id: str, diff: dict[str, Any]) -> None:
        try:
            with self.db.raw_connection() as conn:
                self.audit.log_event(
                    conn,
                    actor_ha_user_id=None,
                    actor_resident_id=None,
                    actor_display_name="system",
                    auth_channel="ingress",
                    action=action,
                    entity_type="auth",
                    entity_id=entity_id,
                    diff=diff,
                )
        except VaultLockedError:
            logger.warning("Skipped DB audit event %s because vault is locked", action)
        except Exception:
            logger.exception("Failed to write audit event %s", action)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        peer_ip = str(client[0]) if client else ""
        if peer_ip not in self.options.ingress_allowed_ips:
            self._best_effort_audit(
                action="auth.ingress_ip_rejected",
                entity_id=peer_ip or "unknown",
                diff={"peer_ip": peer_ip, "path": scope.get("path", "")},
            )
            await _send_json_error(
                send,
                403,
                "ingress_ip_rejected",
                "Forbidden: Ingress listener accepts Supervisor proxy IP only",
            )
            return

        path = str(scope.get("path") or "/")
        if path in _HEALTH_EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        headers_dict: dict[str, str] = {}
        for raw_k, raw_v in scope.get("headers") or []:
            k = raw_k.decode("latin-1").lower()
            if k not in headers_dict:
                headers_dict[k] = raw_v.decode("latin-1")

        ingress_path: str | None = None
        if "x-ingress-path" in headers_dict:
            raw_ingress_path = headers_dict["x-ingress-path"]
            try:
                ingress_path = validate_ingress_path(raw_ingress_path)
            except InvalidIngressPathError:
                await _send_json_error(
                    send,
                    400,
                    "invalid_ingress_path",
                    "Invalid X-Ingress-Path header",
                )
                return

        remote_user_id = headers_dict.get("x-remote-user-id", "").strip()
        if not remote_user_id:
            self._best_effort_audit(
                action="auth.missing_user_id",
                entity_id=path,
                diff={"peer_ip": peer_ip, "path": path},
            )
            await _send_json_error(
                send,
                401,
                "missing_user_id",
                "Missing or empty X-Remote-User-Id header",
            )
            return

        state = scope.setdefault("state", {})
        state["listener"] = "ingress"
        state["ha_user_id"] = remote_user_id
        state["ha_display_name"] = (
            headers_dict.get("x-remote-user-display-name", "").strip() or None
        )
        state["ingress_path"] = ingress_path
        await self.app(scope, receive, send)
