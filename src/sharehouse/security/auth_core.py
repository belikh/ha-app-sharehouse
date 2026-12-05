"""Listener C (:8097) Phase 2 HACS Companion CoreIntegrationBearer middleware."""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING

from starlette.types import ASGIApp, Receive, Scope, Send

from sharehouse.security.auth_ingress import _send_json_error
from sharehouse.security.auth_portal import _STRIP_INGRESS_HEADERS
from sharehouse.security.vault import SecretVault, VaultLockedError

if TYPE_CHECKING:
    from sharehouse.config import RuntimeOptions


class CoreIntegrationAuthMiddleware:
    """Pure ASGI middleware for :8097 enforcing HA Core IP (172.30.32.1) + Bearer token."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        options: RuntimeOptions,
        vault: SecretVault,
    ) -> None:
        self.app = app
        self.options = options
        self.vault = vault

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Unconditionally strip X-Remote-User-* and X-Ingress-Path
        scope["headers"] = [
            (k, v)
            for (k, v) in (scope.get("headers") or [])
            if k.lower() not in _STRIP_INGRESS_HEADERS
        ]

        client = scope.get("client")
        peer_ip = str(client[0]) if client else ""
        if peer_ip not in self.options.core_allowed_ips:
            await _send_json_error(
                send,
                403,
                "core_ip_rejected",
                "Forbidden: Core integration listener accepts HA Core IP only",
            )
            return

        path = str(scope.get("path") or "/")
        if path == "/api/v1/health":
            await self.app(scope, receive, send)
            return

        auth_header = ""
        for raw_k, raw_v in scope.get("headers") or []:
            if raw_k.lower() == b"authorization":
                auth_header = raw_v.decode("latin-1")
                break

        if not auth_header.startswith("Bearer "):
            await _send_json_error(
                send,
                401,
                "missing_bearer_token",
                "Missing CoreIntegrationBearer token",
            )
            return

        presented = auth_header[7:].strip()
        if not presented:
            await _send_json_error(
                send,
                401,
                "invalid_bearer_token",
                "Empty CoreIntegrationBearer token",
            )
            return

        try:
            candidates = self.vault.list_plaintexts_by_category("core_integration")
        except VaultLockedError:
            await _send_json_error(
                send,
                423,
                "vault_locked",
                "Vault is locked; unlock via Ingress :8099",
            )
            return

        matched_secret_id: str | None = None
        for sid, expected in candidates:
            if hmac.compare_digest(expected, presented):
                matched_secret_id = sid
                break

        if matched_secret_id is None:
            await _send_json_error(
                send,
                401,
                "invalid_bearer_token",
                "Invalid CoreIntegrationBearer token",
            )
            return

        state = scope.setdefault("state", {})
        state["listener"] = "core"
        state["core_secret_id"] = matched_secret_id
        await self.app(scope, receive, send)
