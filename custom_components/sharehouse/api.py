"""Async aiohttp client for the ShareHouse Core Integration listener (:8097)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .const import (
    BACKFILL_CATEGORIES,
    DEFAULT_PORT,
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    FORBIDDEN_EXACT_HEADERS,
    FORBIDDEN_HEADER_PREFIXES,
)


class ShareHouseApiError(Exception):
    """Base error raised when ShareHouse :8097 returns an error response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code


class ShareHouseAuthError(ShareHouseApiError):
    """Raised when Bearer authentication or Core listener access fails (401/403)."""


class ShareHouseForbiddenError(ShareHouseApiError):
    """Raised when an Assist caller is denied by ShareHouse RBAC (403)."""


class ShareHouseVaultLockedError(ShareHouseApiError):
    """Raised when the ShareHouse secret vault is locked (423)."""


class ShareHouseConnectionError(ShareHouseApiError):
    """Raised when the ShareHouse :8097 listener cannot be reached."""


def normalise_host_and_scheme(raw_host: str, default_scheme: str = "http") -> tuple[str, str]:
    """Strip any accidental URL scheme or path from a user-supplied host value."""
    cleaned = raw_host.strip()
    if "://" in cleaned:
        parsed = urlsplit(cleaned)
        scheme = parsed.scheme.lower() if parsed.scheme else default_scheme
        host = parsed.hostname or cleaned
        return scheme, host
    return default_scheme, cleaned.strip("/")


def parse_host_port(
    raw_host: str | None,
    raw_port: int | None = None,
    base_url: str | None = None,
) -> tuple[str, str, int]:
    """Resolve (scheme, host, port) from explicit host/port and optional base_url."""
    scheme = "http"
    host = ""
    port = int(raw_port) if raw_port is not None else DEFAULT_PORT

    if raw_host and raw_host.strip():
        candidate = raw_host.strip()
        if "://" in candidate:
            parsed = urlsplit(candidate)
            scheme = parsed.scheme.lower() or "http"
            host = parsed.hostname or ""
            if parsed.port is not None and raw_port is None:
                port = parsed.port
        else:
            host = candidate.strip("/")
    elif base_url and base_url.strip():
        parsed = urlsplit(base_url.strip())
        scheme = parsed.scheme.lower() or "http"
        host = parsed.hostname or ""
        if parsed.port is not None and raw_port is None:
            port = parsed.port

    return scheme, host, port


class ShareHouseApiClient:
    """Async HTTP client talking exclusively to ShareHouse Listener C (:8097).

    Authenticates strictly via ``Authorization: Bearer <token>`` and never emits
    ``X-Remote-User-*`` or ``X-Ingress-Path`` headers.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int = DEFAULT_PORT,
        token: str = "",
        *,
        scheme: str = "http",
        timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        resolved_scheme, resolved_host = normalise_host_and_scheme(host, default_scheme=scheme)
        self._session = session
        self._scheme = resolved_scheme
        self._host = resolved_host
        self._port = int(port)
        self._token = token.strip()
        self._timeout_seconds = float(timeout_seconds)

    @property
    def host(self) -> str:
        """Return the configured ShareHouse hostname."""
        return self._host

    @property
    def port(self) -> int:
        """Return the configured ShareHouse Core Integration port."""
        return self._port

    @property
    def base_url(self) -> str:
        """Return the base URL targeting the :8097 Core Integration listener."""
        return f"{self._scheme}://{self._host}:{self._port}"

    def _build_headers(self, extra_headers: Mapping[str, str] | None = None) -> dict[str, str]:
        """Construct request headers with Bearer auth and strict Ingress header exclusion."""
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        if extra_headers:
            for key, value in extra_headers.items():
                lower = key.lower()
                if lower in FORBIDDEN_EXACT_HEADERS or any(
                    lower.startswith(prefix) for prefix in FORBIDDEN_HEADER_PREFIXES
                ):
                    raise ValueError(
                        f"Header {key!r} is forbidden on ShareHouse Core Integration listener :8097"
                    )
                headers[key] = value
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Execute an authenticated HTTP request against Listener C (:8097)."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = self._build_headers(extra_headers)
        clean_params = (
            {k: str(v) for k, v in params.items() if v is not None} if params is not None else None
        )
        timeout = aiohttp.ClientTimeout(total=self._timeout_seconds)

        try:
            async with self._session.request(
                method.upper(),
                url,
                headers=headers,
                params=clean_params,
                json=json_body,
                timeout=timeout,
            ) as response:
                payload = await self._decode_response(response)
                if response.status >= 400:
                    self._raise_for_status(response.status, payload)
                return payload
        except ShareHouseApiError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise ShareHouseConnectionError(
                f"Unable to connect to ShareHouse at {self.base_url}: {err}"
            ) from err

    @staticmethod
    async def _decode_response(response: aiohttp.ClientResponse) -> Any:
        """Decode JSON payload from an aiohttp response, returning None on empty body."""
        raw_text = await response.text()
        if not raw_text.strip():
            return None
        try:
            return await response.json(content_type=None)
        except Exception:
            return {"message": raw_text}

    @staticmethod
    def _raise_for_status(status: int, payload: Any) -> None:
        """Map ShareHouse ErrorResponse HTTP status codes to typed client exceptions."""
        error_code: str | None = None
        message = f"ShareHouse API returned HTTP {status}"
        if isinstance(payload, dict):
            raw_code = payload.get("error_code")
            if raw_code is not None:
                error_code = str(raw_code)
            raw_msg = payload.get("message") or payload.get("detail")
            if raw_msg:
                message = str(raw_msg)

        if status == 401:
            raise ShareHouseAuthError(message, status_code=status, error_code=error_code)
        if status == 403:
            if error_code in {"core_ip_rejected", "core_listener_only"}:
                raise ShareHouseAuthError(message, status_code=status, error_code=error_code)
            raise ShareHouseForbiddenError(message, status_code=status, error_code=error_code)
        if status == 423:
            raise ShareHouseVaultLockedError(message, status_code=status, error_code=error_code)
        raise ShareHouseApiError(message, status_code=status, error_code=error_code)

    async def async_health(self) -> dict[str, Any]:
        """Check ShareHouse :8097 liveness via GET /api/v1/health."""
        data = await self._request("GET", "/api/v1/health")
        return dict(data) if isinstance(data, dict) else {}

    async def async_get_bootstrap(self) -> dict[str, Any]:
        """Fetch companion metadata via GET /api/v1/integration/bootstrap."""
        data = await self._request("GET", "/api/v1/integration/bootstrap")
        if not isinstance(data, dict):
            raise ShareHouseApiError("Unexpected bootstrap response payload")
        return dict(data)

    async def async_get_energy_backfill(
        self,
        *,
        since_date: str | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch approved utility intervals via GET /api/v1/integration/energy-backfill."""
        if category is not None and category not in BACKFILL_CATEGORIES:
            raise ValueError(
                f"Invalid energy backfill category {category!r}; "
                f"expected one of {', '.join(BACKFILL_CATEGORIES)}"
            )
        data = await self._request(
            "GET",
            "/api/v1/integration/energy-backfill",
            params={"since_date": since_date, "category": category},
        )
        return [dict(item) for item in data] if isinstance(data, list) else []

    async def async_assist_query(
        self,
        *,
        intent: str,
        ha_user_id: str,
        slots: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an RBAC-checked Assist intent via POST /api/v1/integration/assist-query."""
        cleaned_user_id = ha_user_id.strip()
        if not cleaned_user_id:
            raise ValueError("ha_user_id must be a non-empty Home Assistant user UUID")
        body: dict[str, Any] = {
            "intent": intent,
            "ha_user_id": cleaned_user_id,
            "slots": dict(slots) if slots else {},
        }
        data = await self._request("POST", "/api/v1/integration/assist-query", json_body=body)
        if not isinstance(data, dict):
            raise ShareHouseApiError("Unexpected Assist query response payload")
        return dict(data)

    async def async_get_ledger_balances(self) -> dict[str, Any]:
        """Fetch household and per-resident ledger summary via GET /api/v1/ledger/balances."""
        data = await self._request("GET", "/api/v1/ledger/balances")
        return dict(data) if isinstance(data, dict) else {}

    async def async_get_bills(
        self,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Fetch household bills via GET /api/v1/bills."""
        data = await self._request(
            "GET",
            "/api/v1/bills",
            params={"status": status, "limit": limit},
        )
        return dict(data) if isinstance(data, dict) else {"total": 0, "items": []}

    async def async_get_residents(self) -> list[dict[str, Any]]:
        """Fetch residents via GET /api/v1/residents."""
        data = await self._request("GET", "/api/v1/residents")
        return [dict(item) for item in data] if isinstance(data, list) else []

    async def async_get_chores(self) -> list[dict[str, Any]]:
        """Fetch chore definitions via GET /api/v1/chores."""
        data = await self._request("GET", "/api/v1/chores")
        return [dict(item) for item in data] if isinstance(data, list) else []

    async def async_get_chore_occurrences(self) -> list[dict[str, Any]]:
        """Fetch scheduled and open chore occurrences via GET /api/v1/chores/occurrences."""
        data = await self._request("GET", "/api/v1/chores/occurrences")
        return [dict(item) for item in data] if isinstance(data, list) else []

    async def async_complete_chore_occurrence(
        self,
        occurrence_id: str,
        *,
        completed_by_resident_id: str | None = None,
        channel: str = "assist",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Mark a chore occurrence completed via POST /api/v1/chores/occurrences/{id}/complete."""
        body: dict[str, Any] = {"channel": channel}
        if completed_by_resident_id is not None:
            body["completed_by_resident_id"] = completed_by_resident_id
        extra = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        data = await self._request(
            "POST",
            f"/api/v1/chores/occurrences/{occurrence_id}/complete",
            json_body=body,
            extra_headers=extra,
        )
        return dict(data) if isinstance(data, dict) else {}

    async def async_get_consumables(self) -> list[dict[str, Any]]:
        """Fetch shared household supplies via GET /api/v1/consumables."""
        data = await self._request("GET", "/api/v1/consumables")
        return [dict(item) for item in data] if isinstance(data, list) else []

    async def async_create_consumable(
        self,
        *,
        name: str,
        brand_note: str | None = None,
        urgency: str = "normal",
        sync_ha_todo: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Create a shared supply item via POST /api/v1/consumables."""
        body: dict[str, Any] = {
            "name": name,
            "urgency": urgency,
            "sync_ha_todo": sync_ha_todo,
        }
        if brand_note is not None:
            body["brand_note"] = brand_note
        extra = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        data = await self._request(
            "POST",
            "/api/v1/consumables",
            json_body=body,
            extra_headers=extra,
        )
        return dict(data) if isinstance(data, dict) else {}

    async def async_get_calendar_events(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch house calendar events via GET /api/v1/calendar/events."""
        data = await self._request(
            "GET",
            "/api/v1/calendar/events",
            params={"start": start, "end": end},
        )
        return [dict(item) for item in data] if isinstance(data, list) else []
