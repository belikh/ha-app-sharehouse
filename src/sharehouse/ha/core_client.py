"""Home Assistant Core REST & WebSocket client (strictly forbidding POST /core/api/states/*)."""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import websockets

from sharehouse.config import RuntimeOptions
from sharehouse.db.engine import begin_immediate
from sharehouse.security.rbac import ensure_not_guest_expired

logger = logging.getLogger(__name__)


class TransientStateWriteForbiddenError(RuntimeError):
    """Raised if any code attempts transient POST /core/api/states/* entity writes."""


WsRequester = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class HaCoreClient:
    """Async Home Assistant Core & Supervisor REST/WS client.

    Uses Bearer SUPERVISOR_TOKEN via Supervisor proxy when present, and falls back to
    optional direct HA Core access via HA_URL + HA_LONG_LIVED_TOKEN in standalone mode.
    """

    def __init__(
        self,
        options: RuntimeOptions,
        *,
        http_client: httpx.AsyncClient | None = None,
        ws_requester: WsRequester | None = None,
    ) -> None:
        self.options = options
        self._http_client = http_client
        self._ws_requester = ws_requester
        self._ws_task: Any = None

    @property
    def supervisor_url(self) -> str:
        return self.options.supervisor_url.rstrip("/")

    @property
    def supervisor_token(self) -> str | None:
        return self.options.supervisor_token

    @property
    def ha_url(self) -> str | None:
        return self.options.ha_url.rstrip("/") if self.options.ha_url else None

    @property
    def ha_long_lived_token(self) -> str | None:
        return self.options.ha_long_lived_token

    @property
    def uses_llat_fallback(self) -> bool:
        """True when SUPERVISOR_TOKEN is absent and HA_URL + HA_LONG_LIVED_TOKEN are set."""
        return not self.supervisor_token and bool(self.ha_url and self.ha_long_lived_token)

    @property
    def base_url(self) -> str:
        if self.uses_llat_fallback and self.ha_url is not None:
            return self.ha_url
        return self.supervisor_url

    @property
    def auth_token(self) -> str | None:
        if self.supervisor_token:
            return self.supervisor_token
        if self.uses_llat_fallback:
            return self.ha_long_lived_token
        return None

    @property
    def ws_url(self) -> str:
        base = self.base_url
        suffix = "/api/websocket" if self.uses_llat_fallback else "/core/websocket"
        if base.startswith("https://"):
            return "wss://" + base.removeprefix("https://") + suffix
        if base.startswith("http://"):
            return "ws://" + base.removeprefix("http://") + suffix
        return f"ws://{base}{suffix}"

    def _auth_headers(self) -> dict[str, str]:
        token = self.auth_token
        if not token:
            return {}
        return {"Authorization": f"Bearer {token}"}

    def _resolve_rest_path(self, path: str) -> str | None:
        normalised = path.lstrip("/")
        if not self.uses_llat_fallback:
            return normalised
        if normalised.startswith("core/api/"):
            return "api/" + normalised.removeprefix("core/api/")
        if normalised == "core/api":
            return "api"
        if normalised.startswith("api/") or normalised == "api":
            return normalised
        # Supervisor-only endpoints (/services/*, /discovery) are absent on standalone HA Core
        return None

    def _assert_not_states_write(self, method: str, path: str) -> None:
        normalized = path.lstrip("/")
        if method.upper() in {"POST", "PUT", "PATCH"} and (
            normalized.startswith("core/api/states") or normalized.startswith("api/states")
        ):
            raise TransientStateWriteForbiddenError(
                "POST /core/api/states/* is forbidden; use MQTT Discovery or Core integration"
            )

    async def request_rest(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: dict[str, str] | None = None,
        timeout: float = 10.0,
    ) -> Any:
        """Execute an HTTP request against Supervisor or direct HA Core REST API."""
        self._assert_not_states_write(method, path)
        if not self.auth_token:
            logger.debug(
                "Skipping HA REST %s %s (no SUPERVISOR_TOKEN or HA_URL + HA_LONG_LIVED_TOKEN configured)",
                method,
                path,
            )
            return None

        resolved_path = self._resolve_rest_path(path)
        if resolved_path is None:
            logger.debug(
                "Skipping Supervisor-only HA REST %s %s in standalone LLAT mode",
                method,
                path,
            )
            return None

        url = f"{self.base_url}/{resolved_path}"
        headers = self._auth_headers()

        if self._http_client is not None:
            resp = await self._http_client.request(
                method.upper(),
                url,
                headers=headers,
                json=json_body,
                params=params,
                timeout=timeout,
            )
            resp.raise_for_status()
            if not resp.content:
                return None
            return resp.json()

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.request(
                method.upper(),
                url,
                headers=headers,
                json=json_body,
                params=params,
            )
            resp.raise_for_status()
            if not resp.content:
                return None
            return resp.json()

    async def call_ws(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute a single HA Core WebSocket command and return the response envelope."""
        if self._ws_requester is not None:
            return await self._ws_requester(payload)
        token = self.auth_token
        if not token:
            raise RuntimeError(
                "SUPERVISOR_TOKEN or HA_URL + HA_LONG_LIVED_TOKEN is required for HA Core WebSocket calls"
            )

        async with websockets.connect(self.ws_url, open_timeout=5, close_timeout=2) as ws:
            _hello = json.loads(await ws.recv())
            await ws.send(json.dumps({"type": "auth", "access_token": token}))
            auth_resp = json.loads(await ws.recv())
            if auth_resp.get("type") != "auth_ok":
                raise RuntimeError(f"HA Core WS auth failed: {auth_resp.get('type')}")
            cmd = dict(payload)
            cmd.setdefault("id", 1)
            await ws.send(json.dumps(cmd))
            resp = json.loads(await ws.recv())
            if not resp.get("success", False):
                err = resp.get("error") or {}
                raise RuntimeError(
                    f"HA Core WS command {cmd.get('type')} failed: {err.get('message', resp)}"
                )
            return dict(resp)

    async def get_config_auth_list(self) -> list[dict[str, Any]]:
        resp = await self.call_ws({"type": "config/auth/list"})
        result = resp.get("result")
        return list(result) if isinstance(result, list) else []

    async def list_states(self) -> list[dict[str, Any]] | None:
        """Read-only GET /core/api/states (never POST)."""
        res = await self.request_rest("GET", "/core/api/states")
        if res is None:
            return None
        if isinstance(res, list):
            return [dict(item) for item in res if isinstance(item, dict)]
        return []

    async def get_entity_state(self, entity_id: str) -> dict[str, Any] | None:
        """Read-only GET /core/api/states/{entity_id} (never POST)."""
        res = await self.request_rest("GET", f"/core/api/states/{entity_id}")
        return dict(res) if isinstance(res, dict) else None

    async def fire_event(self, event_type: str, payload: dict[str, Any]) -> Any:
        return await self.request_rest(
            "POST",
            f"/core/api/events/{event_type}",
            json_body=payload,
        )

    async def call_service(
        self,
        domain: str,
        service: str,
        service_data: dict[str, Any] | None = None,
        *,
        return_response: bool = False,
    ) -> Any:
        params = {"return_response": "true"} if return_response else None
        return await self.request_rest(
            "POST",
            f"/core/api/services/{domain}/{service}",
            json_body=service_data or {},
            params=params,
        )

    async def call_notify(self, notify_service: str, payload: dict[str, Any]) -> Any:
        service_name = notify_service.removeprefix("notify.")
        return await self.call_service("notify", service_name, payload)

    # -------------------------------------------------------------------------
    # HA todo.* bidirectional sync
    # -------------------------------------------------------------------------
    async def todo_add_item(
        self,
        entity_id: str,
        item: str,
        *,
        description: str | None = None,
        due_date: str | None = None,
    ) -> Any:
        data: dict[str, Any] = {"entity_id": entity_id, "item": item}
        if description:
            data["description"] = description
        if due_date:
            data["due_date"] = due_date
        return await self.call_service("todo", "add_item", data)

    async def todo_update_item(
        self,
        entity_id: str,
        item: str,
        *,
        rename: str | None = None,
        status: str | None = None,
        description: str | None = None,
    ) -> Any:
        data: dict[str, Any] = {"entity_id": entity_id, "item": item}
        if rename is not None:
            data["rename"] = rename
        if status is not None:
            data["status"] = status
        if description is not None:
            data["description"] = description
        return await self.call_service("todo", "update_item", data)

    async def todo_remove_item(self, entity_id: str, item: str) -> Any:
        return await self.call_service(
            "todo", "remove_item", {"entity_id": entity_id, "item": item}
        )

    async def todo_get_items(self, entity_id: str) -> list[dict[str, Any]]:
        resp = await self.call_service(
            "todo",
            "get_items",
            {"entity_id": entity_id},
            return_response=True,
        )
        if not isinstance(resp, dict):
            return []
        svc_resp = resp.get("service_response") or resp
        entity_block = svc_resp.get(entity_id) if isinstance(svc_resp, dict) else None
        if isinstance(entity_block, dict) and isinstance(entity_block.get("items"), list):
            return [dict(it) for it in entity_block["items"]]
        return []

    # -------------------------------------------------------------------------
    # HA calendar.* sync (REST create + GET /core/api/calendars uid + WS delete)
    # -------------------------------------------------------------------------
    async def calendar_create_event(
        self,
        entity_id: str,
        *,
        summary: str,
        start_date_time: str | None = None,
        end_date_time: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        description: str | None = None,
        rrule: str | None = None,
    ) -> Any:
        data: dict[str, Any] = {"entity_id": entity_id, "summary": summary}
        if start_date_time and end_date_time:
            data["start_date_time"] = start_date_time
            data["end_date_time"] = end_date_time
        elif start_date and end_date:
            data["start_date"] = start_date
            data["end_date"] = end_date
        if description:
            data["description"] = description
        if rrule:
            data["rrule"] = rrule
        return await self.call_service("calendar", "create_event", data)

    async def calendar_list_events(
        self,
        entity_id: str,
        *,
        start: str,
        end: str,
    ) -> list[dict[str, Any]]:
        """GET /core/api/calendars/{entity_id}?start=...&end=... (returns uid per event)."""
        resp = await self.request_rest(
            "GET",
            f"/core/api/calendars/{entity_id}",
            params={"start": start, "end": end},
        )
        if isinstance(resp, list):
            return [dict(item) for item in resp]
        return []

    async def calendar_delete_event(
        self,
        entity_id: str,
        uid: str,
        *,
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> dict[str, Any]:
        """Delete HA calendar event exclusively via Core WebSocket calendar/event/delete."""
        cmd: dict[str, Any] = {
            "type": "calendar/event/delete",
            "entity_id": entity_id,
            "uid": uid,
        }
        if recurrence_id is not None:
            cmd["recurrence_id"] = recurrence_id
        if recurrence_range is not None:
            cmd["recurrence_range"] = recurrence_range
        return await self.call_ws(cmd)

    # -------------------------------------------------------------------------
    # Recorder statistics & Supervisor services/discovery
    # -------------------------------------------------------------------------
    async def get_recorder_statistics_during_period(
        self,
        statistic_ids: list[str],
        *,
        start_time: str,
        end_time: str | None = None,
        period: str = "day",
        types: list[str] | None = None,
    ) -> dict[str, Any]:
        cmd: dict[str, Any] = {
            "type": "recorder/statistics_during_period",
            "start_time": start_time,
            "statistic_ids": statistic_ids,
            "period": period,
            "types": types or ["sum", "state", "mean"],
        }
        if end_time is not None:
            cmd["end_time"] = end_time
        resp = await self.call_ws(cmd)
        result = resp.get("result")
        return dict(result) if isinstance(result, dict) else {}

    async def get_mqtt_service_config(self) -> dict[str, Any] | None:
        try:
            resp = await self.request_rest("GET", "/services/mqtt")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {400, 404}:
                return None
            raise
        except Exception as exc:
            logger.info("MQTT Supervisor service discovery unavailable: %s", exc)
            return None
        if isinstance(resp, dict):
            data = resp.get("data", resp)
            if isinstance(data, dict) and data.get("host"):
                return dict(data)
        return None

    async def announce_discovery(self, config_payload: dict[str, Any]) -> Any:
        return await self.request_rest(
            "POST",
            "/discovery",
            json_body={"service": "sharehouse", "config": config_payload},
        )

    # -------------------------------------------------------------------------
    # NFC tag_scanned event handler
    # -------------------------------------------------------------------------
    async def handle_tag_scanned(
        self,
        conn: sqlite3.Connection,
        event: dict[str, Any],
        *,
        event_bus: Any = None,
        audit: Any = None,
    ) -> dict[str, Any]:
        """Process HA tag_scanned event verifying event.context.user_id."""
        data = event.get("data") or {}
        context = event.get("context") or {}
        tag_id = str(data.get("tag_id") or "").strip()
        ha_user_id = str(context.get("user_id") or "").strip()

        if not tag_id or not ha_user_id:
            return {"handled": False, "reason": "missing_tag_or_user_id"}

        res_row = conn.execute(
            """
            SELECT id, display_name, role, is_active, expires_at
            FROM residents
            WHERE ha_user_id = ?;
            """,
            (ha_user_id,),
        ).fetchone()
        if res_row is None or int(res_row["is_active"]) == 0:
            return {"handled": False, "reason": "unmapped_or_inactive_resident"}

        if res_row["role"] == "guest":
            from sharehouse.security.rbac import CallerIdentity

            ident = CallerIdentity(
                resident_id=str(res_row["id"]),
                display_name=str(res_row["display_name"]),
                role="guest",
                ha_user_id=ha_user_id,
                auth_channel="actionable_notification",
                is_active=True,
                expires_at=res_row["expires_at"],
            )
            ensure_not_guest_expired(ident)

        if res_row["role"] == "former_tenant":
            return {"handled": False, "reason": "former_tenant_forbidden"}

        resident_id = str(res_row["id"])
        now_iso = _utc_now_iso()

        # Check chore NFC tag match
        chore_row = conn.execute(
            "SELECT id, name FROM chores WHERE nfc_tag_id = ? AND is_active = 1;",
            (tag_id,),
        ).fetchone()
        if chore_row is not None:
            from sharehouse.ops.chores import complete_chore_occurrence

            occ = conn.execute(
                """
                SELECT id FROM chore_assignments
                WHERE chore_id = ? AND status IN ('DUE', 'OVERDUE_GENTLE', 'SCHEDULED', 'SNOOZED', 'SWAPPED')
                ORDER BY due_at ASC LIMIT 1;
                """,
                (str(chore_row["id"]),),
            ).fetchone()
            if occ is None:
                return {"handled": False, "reason": "no_open_chore_occurrence"}

            result = await complete_chore_occurrence(
                conn,
                occurrence_id=str(occ["id"]),
                completed_by_resident_id=resident_id,
                channel="nfc_tag",
                actor_ha_user_id=ha_user_id,
                actor_display_name=str(res_row["display_name"]),
                auth_channel="actionable_notification",
                event_bus=event_bus,
                audit=audit,
            )
            return {"handled": True, "kind": "chore_completed", "occurrence": result}

        # Check consumable NFC tag match (idempotent restock flag)
        cons_row = conn.execute(
            "SELECT id, name, status, ha_todo_item_uid FROM consumables WHERE nfc_tag_id = ?;",
            (tag_id,),
        ).fetchone()
        if cons_row is not None:
            with begin_immediate(conn):
                if str(cons_row["status"]) != "NEEDED":
                    conn.execute(
                        "UPDATE consumables SET status = 'NEEDED', updated_at = ? WHERE id = ?;",
                        (now_iso, str(cons_row["id"])),
                    )
            hs = conn.execute(
                "SELECT ha_todo_entity_id FROM house_settings WHERE house_id = 'default';"
            ).fetchone()
            if hs and hs["ha_todo_entity_id"] and not cons_row["ha_todo_item_uid"]:
                await self.todo_add_item(str(hs["ha_todo_entity_id"]), str(cons_row["name"]))
            return {
                "handled": True,
                "kind": "consumable_restock_flagged",
                "consumable_id": str(cons_row["id"]),
            }

        return {"handled": False, "reason": "unknown_tag", "tag_id": tag_id}

    def create_ws_event_id(self) -> str:
        return uuid.uuid4().hex
