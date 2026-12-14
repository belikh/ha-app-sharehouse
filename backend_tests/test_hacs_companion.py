"""Comprehensive tests for Phase 2 Home Assistant HACS Companion Integration (:8097)."""

from __future__ import annotations

import importlib
import json
import sys
import types
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import IntEnum, IntFlag, StrEnum
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.ledger.service import LedgerLineInput, LedgerService

REPO_ROOT = Path(__file__).resolve().parent.parent
INTEGRATION_DIR = REPO_ROOT / "custom_components" / "sharehouse"
HACS_JSON_PATH = REPO_ROOT / "hacs.json"
CORE_CLIENT = ("172.30.32.1", 52000)
INGRESS_CLIENT = ("172.30.32.2", 50000)
CORE_TOKEN = "hacs-companion-vaulted-bearer-token-0123456789abcdef"


# -----------------------------------------------------------------------------
# Minimal faithful Home Assistant / aiohttp / voluptuous test shims
# (restored on module teardown so other backend_tests remain isolated)
# -----------------------------------------------------------------------------
class _ShimClientError(Exception):
    """Stub aiohttp.ClientError."""


class _ShimClientTimeout:
    def __init__(self, total: float | None = None) -> None:
        self.total = total


class _ShimVolInvalid(Exception):
    """Stub voluptuous.Invalid."""


class _ShimMarker:
    def __init__(self, schema: str, default: Any = None) -> None:
        self.schema = schema
        self.default = default

    def __hash__(self) -> int:
        return hash((type(self).__name__, self.schema))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _ShimMarker):
            return self.schema == other.schema
        return self.schema == other


class _ShimRequired(_ShimMarker):
    pass


class _ShimOptional(_ShimMarker):
    pass


class _ShimSchema:
    def __init__(self, schema: dict[Any, Any]) -> None:
        self.schema = schema

    def __call__(self, data: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, validator in self.schema.items():
            name = key.schema if isinstance(key, _ShimMarker) else key
            if name not in data:
                if isinstance(key, _ShimRequired):
                    if key.default is not None:
                        result[name] = key.default
                    else:
                        raise _ShimVolInvalid(f"required key not provided @ data[{name!r}]")
                continue
            val = data[name]
            if callable(validator):
                val = validator(val)
            result[name] = val
        return result


def _shim_vol_all(*validators: Any) -> Callable[[Any], Any]:
    def _apply(val: Any) -> Any:
        out = val
        for fn in validators:
            out = fn(out)
        return out

    return _apply


def _shim_vol_coerce(target_type: type[Any]) -> Callable[[Any], Any]:
    return lambda val: target_type(val)


def _shim_vol_range(*, min: int | None = None, max: int | None = None) -> Callable[[Any], Any]:
    def _check(val: Any) -> Any:
        if min is not None and val < min:
            raise _ShimVolInvalid(f"value must be at least {min}")
        if max is not None and val > max:
            raise _ShimVolInvalid(f"value must be at most {max}")
        return val

    return _check


def _shim_vol_in(container: Any) -> Callable[[Any], Any]:
    def _check(val: Any) -> Any:
        if val not in container:
            raise _ShimVolInvalid(f"value {val!r} not in {container!r}")
        return val

    return _check


class _FakeConfigEntry:
    def __init__(
        self,
        *,
        entry_id: str = "entry_sharehouse_1",
        domain: str = "sharehouse",
        title: str = "ShareHouse",
        data: dict[str, Any] | None = None,
        unique_id: str | None = "d49a5b82_sharehouse",
    ) -> None:
        self.entry_id = entry_id
        self.domain = domain
        self.title = title
        self.data = dict(data or {})
        self.unique_id = unique_id
        self.runtime_data: Any = None
        self._on_unload: list[Callable[[], None]] = []

    def async_on_unload(self, func: Callable[[], None]) -> None:
        self._on_unload.append(func)

    def run_unload_callbacks(self) -> None:
        for fn in self._on_unload:
            fn()
        self._on_unload.clear()


class _FakeServiceRegistry:
    def __init__(self) -> None:
        self._handlers: dict[tuple[str, str], tuple[Callable[..., Any], Any, Any]] = {}

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self._handlers

    def async_register(
        self,
        domain: str,
        service: str,
        handler: Callable[..., Any],
        schema: Any = None,
        supports_response: Any = None,
    ) -> None:
        self._handlers[(domain, service)] = (handler, schema, supports_response)

    def async_remove(self, domain: str, service: str) -> None:
        self._handlers.pop((domain, service), None)

    async def async_call(
        self,
        domain: str,
        service: str,
        service_data: dict[str, Any] | None = None,
        *,
        blocking: bool = True,
        return_response: bool = False,
    ) -> Any:
        handler, schema, _supports = self._handlers[(domain, service)]
        payload = dict(service_data or {})
        if schema is not None:
            payload = schema(payload)
        call = types.SimpleNamespace(domain=domain, service=service, data=payload)
        return await handler(call)


class _FakeConfigEntriesManager:
    def __init__(self, hass: _FakeHass) -> None:
        self._hass = hass
        self._entries: dict[str, _FakeConfigEntry] = {}
        self.forwarded_platforms: list[tuple[str, list[Any]]] = []
        self.unloaded_platforms: list[tuple[str, list[Any]]] = []
        self.entities_by_platform: dict[str, list[Any]] = {}

    def add_entry(self, entry: _FakeConfigEntry) -> None:
        self._entries[entry.entry_id] = entry

    def async_get_entry(self, entry_id: str) -> _FakeConfigEntry | None:
        return self._entries.get(entry_id)

    def async_entries(self, domain: str | None = None) -> list[_FakeConfigEntry]:
        if domain is None:
            return list(self._entries.values())
        return [e for e in self._entries.values() if e.domain == domain]

    async def async_forward_entry_setups(
        self, entry: _FakeConfigEntry, platforms: list[Any]
    ) -> None:
        self.forwarded_platforms.append((entry.entry_id, list(platforms)))
        for plat in platforms:
            plat_name = str(plat)
            mod = importlib.import_module(f"custom_components.sharehouse.{plat_name}")
            added: list[Any] = self.entities_by_platform.setdefault(plat_name, [])

            def _add(new_entities: list[Any], *, _bucket: list[Any] = added) -> None:
                _bucket.extend(new_entities)

            await mod.async_setup_entry(self._hass, entry, _add)

    async def async_unload_platforms(self, entry: _FakeConfigEntry, platforms: list[Any]) -> bool:
        self.unloaded_platforms.append((entry.entry_id, list(platforms)))
        entry.run_unload_callbacks()
        return True


class _FakeHass:
    def __init__(
        self,
        *,
        session: Any = None,
        components: set[str] | None = None,
    ) -> None:
        self.data: dict[str, Any] = {}
        self.services = _FakeServiceRegistry()
        self.config_entries = _FakeConfigEntriesManager(self)
        self.config = types.SimpleNamespace(
            components=set(components) if components is not None else {"recorder"}
        )
        self._test_session = session
        self.registered_intents: dict[str, Any] = {}
        self.external_statistics_calls: list[tuple[Any, list[Any]]] = []


def _install_ha_shims() -> dict[str, Any]:
    """Install lightweight Home Assistant / aiohttp / voluptuous shims into sys.modules."""
    saved: dict[str, Any] = {}

    def _register_module(name: str, mod: types.ModuleType) -> None:
        if name not in saved:
            saved[name] = sys.modules.get(name)
        sys.modules[name] = mod

    # aiohttp shim
    aiohttp_mod = types.ModuleType("aiohttp")
    aiohttp_mod.ClientError = _ShimClientError  # type: ignore[attr-defined]
    aiohttp_mod.ClientTimeout = _ShimClientTimeout  # type: ignore[attr-defined]
    aiohttp_mod.ClientSession = object  # type: ignore[attr-defined]
    aiohttp_mod.ClientResponse = object  # type: ignore[attr-defined]
    _register_module("aiohttp", aiohttp_mod)

    # voluptuous shim
    vol_mod = types.ModuleType("voluptuous")
    vol_mod.Schema = _ShimSchema  # type: ignore[attr-defined]
    vol_mod.Required = _ShimRequired  # type: ignore[attr-defined]
    vol_mod.Optional = _ShimOptional  # type: ignore[attr-defined]
    vol_mod.All = _shim_vol_all  # type: ignore[attr-defined]
    vol_mod.Coerce = _shim_vol_coerce  # type: ignore[attr-defined]
    vol_mod.Range = _shim_vol_range  # type: ignore[attr-defined]
    vol_mod.In = _shim_vol_in  # type: ignore[attr-defined]
    vol_mod.Invalid = _ShimVolInvalid  # type: ignore[attr-defined]
    _register_module("voluptuous", vol_mod)

    # homeassistant package hierarchy
    for pkg in (
        "homeassistant",
        "homeassistant.components",
        "homeassistant.components.recorder",
        "homeassistant.helpers",
        "homeassistant.helpers.service_info",
    ):
        m = types.ModuleType(pkg)
        m.__path__ = []
        _register_module(pkg, m)

    # homeassistant.const
    class _Platform(StrEnum):
        SENSOR = "sensor"
        CALENDAR = "calendar"
        TODO = "todo"

    const_mod = types.ModuleType("homeassistant.const")
    const_mod.Platform = _Platform  # type: ignore[attr-defined]
    _register_module("homeassistant.const", const_mod)

    # homeassistant.exceptions
    class _HomeAssistantError(Exception):
        pass

    class _ServiceValidationError(_HomeAssistantError):
        pass

    class _ConfigEntryAuthFailed(_HomeAssistantError):
        pass

    class _ConfigEntryNotReady(_HomeAssistantError):
        pass

    exc_mod = types.ModuleType("homeassistant.exceptions")
    exc_mod.HomeAssistantError = _HomeAssistantError  # type: ignore[attr-defined]
    exc_mod.ServiceValidationError = _ServiceValidationError  # type: ignore[attr-defined]
    exc_mod.ConfigEntryAuthFailed = _ConfigEntryAuthFailed  # type: ignore[attr-defined]
    exc_mod.ConfigEntryNotReady = _ConfigEntryNotReady  # type: ignore[attr-defined]
    _register_module("homeassistant.exceptions", exc_mod)

    # homeassistant.core
    class _SupportsResponse(StrEnum):
        NONE = "none"
        OPTIONAL = "optional"
        ONLY = "only"

    core_mod = types.ModuleType("homeassistant.core")
    core_mod.HomeAssistant = _FakeHass  # type: ignore[attr-defined]
    core_mod.ServiceCall = object  # type: ignore[attr-defined]
    core_mod.ServiceResponse = dict[str, Any]  # type: ignore[attr-defined]
    core_mod.SupportsResponse = _SupportsResponse  # type: ignore[attr-defined]
    core_mod.callback = lambda fn: fn  # type: ignore[attr-defined]
    _register_module("homeassistant.core", core_mod)

    # homeassistant.config_entries
    class _AbortFlow(Exception):
        def __init__(self, reason: str) -> None:
            super().__init__(reason)
            self.reason = reason

    class _ConfigFlow:
        def __init_subclass__(cls, *, domain: str | None = None, **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)
            cls.DOMAIN = domain

        hass: Any = None
        context: dict[str, Any]
        _unique_id: str | None = None

        def _ensure_ctx(self) -> None:
            if not hasattr(self, "context") or self.context is None:
                self.context = {}

        async def async_set_unique_id(self, unique_id: str | None) -> None:
            self._unique_id = unique_id

        def _abort_if_unique_id_configured(
            self,
            updates: dict[str, Any] | None = None,
        ) -> None:
            if not self._unique_id or self.hass is None:
                return
            for existing in self.hass.config_entries.async_entries(getattr(self, "DOMAIN", None)):
                if existing.unique_id == self._unique_id:
                    if updates:
                        existing.data.update(updates)
                    raise _AbortFlow("already_configured")

        def async_show_form(
            self,
            *,
            step_id: str,
            data_schema: Any = None,
            errors: dict[str, str] | None = None,
            description_placeholders: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def async_create_entry(
            self,
            *,
            title: str,
            data: dict[str, Any],
        ) -> dict[str, Any]:
            entry = _FakeConfigEntry(
                entry_id=f"entry_{self._unique_id or 'manual'}",
                domain=getattr(self, "DOMAIN", "sharehouse"),
                title=title,
                data=data,
                unique_id=self._unique_id,
            )
            if self.hass is not None:
                self.hass.config_entries.add_entry(entry)
            return {
                "type": "create_entry",
                "title": title,
                "data": data,
                "result": entry,
            }

        def async_abort(self, *, reason: str) -> dict[str, Any]:
            return {"type": "abort", "reason": reason}

        def async_update_reload_and_abort(
            self,
            entry: _FakeConfigEntry,
            *,
            data_updates: dict[str, Any] | None = None,
            reason: str = "reauth_successful",
        ) -> dict[str, Any]:
            if data_updates:
                entry.data.update(data_updates)
            return {"type": "abort", "reason": reason}

    ce_mod = types.ModuleType("homeassistant.config_entries")
    ce_mod.ConfigEntry = _FakeConfigEntry  # type: ignore[attr-defined]
    ce_mod.ConfigFlow = _ConfigFlow  # type: ignore[attr-defined]
    ce_mod.ConfigFlowResult = dict[str, Any]  # type: ignore[attr-defined]
    ce_mod.AbortFlow = _AbortFlow  # type: ignore[attr-defined]
    _register_module("homeassistant.config_entries", ce_mod)

    # homeassistant.helpers.aiohttp_client
    aio_helper = types.ModuleType("homeassistant.helpers.aiohttp_client")
    aio_helper.async_get_clientsession = lambda hass: hass._test_session  # type: ignore[attr-defined]
    _register_module("homeassistant.helpers.aiohttp_client", aio_helper)

    # homeassistant.helpers.device_registry
    class _DeviceInfo(dict[str, Any]):
        pass

    dev_reg = types.ModuleType("homeassistant.helpers.device_registry")
    dev_reg.DeviceInfo = _DeviceInfo  # type: ignore[attr-defined]
    _register_module("homeassistant.helpers.device_registry", dev_reg)

    # homeassistant.helpers.entity_platform
    ep_mod = types.ModuleType("homeassistant.helpers.entity_platform")
    ep_mod.AddEntitiesCallback = Any  # type: ignore[attr-defined]
    _register_module("homeassistant.helpers.entity_platform", ep_mod)

    # homeassistant.helpers.service_info.hassio
    @dataclass(slots=True)
    class _HassioServiceInfo:
        config: dict[str, Any]
        name: str = "ShareHouse"
        slug: str = "d49a5b82_sharehouse"
        uuid: str = "uuid-sharehouse-1"

    hassio_mod = types.ModuleType("homeassistant.helpers.service_info.hassio")
    hassio_mod.HassioServiceInfo = _HassioServiceInfo  # type: ignore[attr-defined]
    _register_module("homeassistant.helpers.service_info.hassio", hassio_mod)

    # homeassistant.helpers.update_coordinator
    class _UpdateFailed(Exception):
        pass

    class _DataUpdateCoordinator:
        def __class_getitem__(cls, _item: Any) -> type[_DataUpdateCoordinator]:
            return cls

        def __init__(
            self,
            hass: Any,
            logger: Any,
            *,
            name: str,
            update_interval: timedelta | None = None,
            config_entry: Any = None,
        ) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.update_interval = update_interval
            self.config_entry = config_entry
            self.data: Any = None
            self.last_update_success: bool = True
            self._listeners: list[Callable[[], None]] = []

        async def _async_update_data(self) -> Any:
            raise NotImplementedError

        async def async_refresh(self) -> None:
            try:
                self.data = await self._async_update_data()
                self.last_update_success = True
            except (_ConfigEntryAuthFailed, _UpdateFailed):
                self.last_update_success = False
                raise
            for listener in list(self._listeners):
                listener()

        async def async_config_entry_first_refresh(self) -> None:
            try:
                await self.async_refresh()
            except _UpdateFailed as err:
                raise _ConfigEntryNotReady(str(err)) from err

        async def async_request_refresh(self) -> None:
            await self.async_refresh()

        def async_add_listener(self, update_callback: Callable[[], None]) -> Callable[[], None]:
            self._listeners.append(update_callback)

            def _remove() -> None:
                if update_callback in self._listeners:
                    self._listeners.remove(update_callback)

            return _remove

    class _CoordinatorEntity:
        def __class_getitem__(cls, _item: Any) -> type[_CoordinatorEntity]:
            return cls

        def __init__(self, coordinator: Any) -> None:
            self.coordinator = coordinator

        @property
        def available(self) -> bool:
            return bool(self.coordinator.last_update_success)

    uc_mod = types.ModuleType("homeassistant.helpers.update_coordinator")
    uc_mod.DataUpdateCoordinator = _DataUpdateCoordinator  # type: ignore[attr-defined]
    uc_mod.CoordinatorEntity = _CoordinatorEntity  # type: ignore[attr-defined]
    uc_mod.UpdateFailed = _UpdateFailed  # type: ignore[attr-defined]
    _register_module("homeassistant.helpers.update_coordinator", uc_mod)

    # homeassistant.helpers.intent
    class _IntentHandleError(Exception):
        def __init__(self, message: str = "", error_code: str = "") -> None:
            super().__init__(message)
            self.message = message
            self.error_code = error_code

    class _IntentResponse:
        def __init__(self, language: str = "en") -> None:
            self.language = language
            self.speech: dict[str, Any] = {}

        def async_set_speech(self, speech: str, speech_type: str = "plain") -> None:
            self.speech[speech_type] = {"speech": speech}

    @dataclass
    class _Intent:
        hass: Any
        platform: str
        intent_type: str
        slots: dict[str, Any] = field(default_factory=dict)
        text_input: str | None = None
        context: Any = None
        language: str = "en"

        def create_response(self) -> _IntentResponse:
            return _IntentResponse(language=self.language)

    class _IntentHandler:
        intent_type: str
        slot_schema: dict[Any, Any] | None = None

        def async_validate_slots(self, slots: dict[str, Any]) -> dict[str, Any]:
            if not self.slot_schema:
                return slots
            validated: dict[str, Any] = {}
            for key, validator in self.slot_schema.items():
                name = key.schema if isinstance(key, _ShimMarker) else key
                if name not in slots:
                    if isinstance(key, _ShimRequired):
                        raise _IntentHandleError(f"Missing required slot {name!r}", "invalid_slot")
                    continue
                raw_entry = slots[name]
                raw_val = raw_entry.get("value") if isinstance(raw_entry, dict) else raw_entry
                checked = validator(raw_val) if callable(validator) else raw_val
                validated[name] = {"value": checked}
            return validated

    def _non_empty_string(val: Any) -> str:
        s = str(val or "").strip()
        if not s:
            raise _ShimVolInvalid("Expected non-empty string")
        return s

    def _async_register_intent(hass: _FakeHass, handler: Any) -> None:
        hass.registered_intents[handler.intent_type] = handler

    intent_mod = types.ModuleType("homeassistant.helpers.intent")
    intent_mod.Intent = _Intent  # type: ignore[attr-defined]
    intent_mod.IntentHandler = _IntentHandler  # type: ignore[attr-defined]
    intent_mod.IntentResponse = _IntentResponse  # type: ignore[attr-defined]
    intent_mod.IntentHandleError = _IntentHandleError  # type: ignore[attr-defined]
    intent_mod.non_empty_string = _non_empty_string  # type: ignore[attr-defined]
    intent_mod.async_register = _async_register_intent  # type: ignore[attr-defined]
    _register_module("homeassistant.helpers.intent", intent_mod)
    sys.modules["homeassistant.helpers"].intent = intent_mod  # type: ignore[attr-defined]

    # homeassistant.components.sensor
    class _SensorDeviceClass(StrEnum):
        MONETARY = "monetary"
        DATE = "date"
        TIMESTAMP = "timestamp"

    class _SensorStateClass(StrEnum):
        MEASUREMENT = "measurement"
        TOTAL = "total"
        TOTAL_INCREASING = "total_increasing"

    @dataclass(frozen=True, kw_only=True)
    class _SensorEntityDescription:
        key: str
        translation_key: str | None = None
        name: str | None = None
        icon: str | None = None
        device_class: Any = None
        state_class: Any = None
        native_unit_of_measurement: str | None = None

    class _SensorEntity:
        _attr_unique_id: str | None = None
        _attr_device_info: Any = None
        _attr_name: str | None = None

        @property
        def unique_id(self) -> str | None:
            return self._attr_unique_id

        @property
        def device_info(self) -> Any:
            return self._attr_device_info

        @property
        def name(self) -> str | None:
            if hasattr(self, "entity_description") and self.entity_description.name:
                return str(self.entity_description.name)
            return self._attr_name

    sensor_mod = types.ModuleType("homeassistant.components.sensor")
    sensor_mod.SensorDeviceClass = _SensorDeviceClass  # type: ignore[attr-defined]
    sensor_mod.SensorStateClass = _SensorStateClass  # type: ignore[attr-defined]
    sensor_mod.SensorEntityDescription = _SensorEntityDescription  # type: ignore[attr-defined]
    sensor_mod.SensorEntity = _SensorEntity  # type: ignore[attr-defined]
    _register_module("homeassistant.components.sensor", sensor_mod)

    # homeassistant.components.calendar
    @dataclass(slots=True)
    class _CalendarEvent:
        start: date | datetime
        end: date | datetime
        summary: str
        description: str | None = None
        location: str | None = None
        uid: str | None = None
        rrule: str | None = None

    class _CalendarEntity:
        _attr_unique_id: str | None = None
        _attr_device_info: Any = None
        _attr_name: str | None = None

        @property
        def unique_id(self) -> str | None:
            return self._attr_unique_id

        @property
        def device_info(self) -> Any:
            return self._attr_device_info

    cal_mod = types.ModuleType("homeassistant.components.calendar")
    cal_mod.CalendarEntity = _CalendarEntity  # type: ignore[attr-defined]
    cal_mod.CalendarEvent = _CalendarEvent  # type: ignore[attr-defined]
    _register_module("homeassistant.components.calendar", cal_mod)

    # homeassistant.components.todo
    class _TodoItemStatus(StrEnum):
        NEEDS_ACTION = "needs_action"
        COMPLETED = "completed"

    class _TodoListEntityFeature(IntFlag):
        CREATE_TODO_ITEM = 1
        DELETE_TODO_ITEM = 2
        UPDATE_TODO_ITEM = 4
        MOVE_TODO_ITEM = 8
        SET_DUE_DATE_ON_ITEM = 16
        SET_DUE_DATETIME_ON_ITEM = 32
        SET_DESCRIPTION_ON_ITEM = 64

    @dataclass(slots=True)
    class _TodoItem:
        summary: str | None = None
        uid: str | None = None
        status: _TodoItemStatus | None = None
        due: date | datetime | None = None
        description: str | None = None

    class _TodoListEntity:
        _attr_unique_id: str | None = None
        _attr_device_info: Any = None
        _attr_name: str | None = None
        _attr_supported_features: int = 0

        @property
        def unique_id(self) -> str | None:
            return self._attr_unique_id

        @property
        def device_info(self) -> Any:
            return self._attr_device_info

        @property
        def supported_features(self) -> int:
            return int(self._attr_supported_features)

    todo_mod = types.ModuleType("homeassistant.components.todo")
    todo_mod.TodoItem = _TodoItem  # type: ignore[attr-defined]
    todo_mod.TodoItemStatus = _TodoItemStatus  # type: ignore[attr-defined]
    todo_mod.TodoListEntity = _TodoListEntity  # type: ignore[attr-defined]
    todo_mod.TodoListEntityFeature = _TodoListEntityFeature  # type: ignore[attr-defined]
    _register_module("homeassistant.components.todo", todo_mod)

    # homeassistant.components.recorder.models & statistics
    class _StatisticMeanType(IntEnum):
        NONE = 0
        ARITHMETIC = 1
        CIRCULAR = 2

    def _statistic_metadata(**kwargs: Any) -> dict[str, Any]:
        return dict(kwargs)

    def _statistic_data(**kwargs: Any) -> dict[str, Any]:
        return dict(kwargs)

    def _async_add_external_statistics(
        hass: _FakeHass,
        metadata: dict[str, Any],
        statistics: list[dict[str, Any]],
    ) -> None:
        hass.external_statistics_calls.append((metadata, list(statistics)))

    rec_models = types.ModuleType("homeassistant.components.recorder.models")
    rec_models.StatisticMeanType = _StatisticMeanType  # type: ignore[attr-defined]
    rec_models.StatisticMetaData = _statistic_metadata  # type: ignore[attr-defined]
    rec_models.StatisticData = _statistic_data  # type: ignore[attr-defined]
    _register_module("homeassistant.components.recorder.models", rec_models)

    rec_stats = types.ModuleType("homeassistant.components.recorder.statistics")
    rec_stats.async_add_external_statistics = _async_add_external_statistics  # type: ignore[attr-defined]
    _register_module("homeassistant.components.recorder.statistics", rec_stats)

    return saved


def _restore_sys_modules(saved: dict[str, Any]) -> None:
    for name in list(sys.modules):
        if name == "custom_components" or name.startswith("custom_components.sharehouse"):
            sys.modules.pop(name, None)
    for name, original in saved.items():
        if original is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = original


@pytest.fixture(scope="module", autouse=True)
def _ha_test_environment() -> Iterator[None]:
    """Install HA/aiohttp/voluptuous shims and put repo root on sys.path for this module."""
    saved_modules = _install_ha_shims()
    repo_str = str(REPO_ROOT)
    added_path = False
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)
        added_path = True
    try:
        yield
    finally:
        _restore_sys_modules(saved_modules)
        if added_path and repo_str in sys.path:
            sys.path.remove(repo_str)


# -----------------------------------------------------------------------------
# Live ASGI -> aiohttp.ClientSession adapter recording every outbound header
# -----------------------------------------------------------------------------
class _AsgiResponseAdapter:
    def __init__(self, httpx_resp: httpx.Response) -> None:
        self._resp = httpx_resp
        self.status = httpx_resp.status_code

    async def text(self) -> str:
        return self._resp.text

    async def json(self, content_type: str | None = None) -> Any:
        return self._resp.json()


class _AsgiAiohttpSession:
    """Adapter presenting an aiohttp.ClientSession interface backed by live FastAPI ASGI."""

    def __init__(
        self,
        app: Any,
        *,
        client_addr: tuple[str, int] = CORE_CLIENT,
        fail_with: Exception | None = None,
    ) -> None:
        self._app = app
        self._client_addr = client_addr
        self._fail_with = fail_with
        self.recorded_requests: list[dict[str, Any]] = []

    @asynccontextmanager
    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        json: Any = None,
        timeout: Any = None,
    ) -> AsyncIterator[_AsgiResponseAdapter]:
        self.recorded_requests.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers or {}),
                "params": dict(params or {}) if params else None,
                "json": json,
            }
        )
        if self._fail_with is not None:
            raise self._fail_with

        parsed = httpx.URL(url)
        path_only = parsed.path
        transport = ASGITransport(app=self._app, client=self._client_addr)
        async with AsyncClient(
            transport=transport, base_url="http://d49a5b82-sharehouse:8097"
        ) as ac:
            resp = await ac.request(
                method,
                path_only,
                headers=headers,
                params=params,
                json=json,
            )
            yield _AsgiResponseAdapter(resp)


def _assert_strict_bearer_headers_only(requests: list[dict[str, Any]], expected_token: str) -> None:
    """Assert every recorded :8097 request sends Bearer auth and zero X-Remote-User-* headers."""
    assert requests, "Expected at least one outbound HTTP request"
    for req in requests:
        lower_hdrs = {k.lower(): v for k, v in req["headers"].items()}
        assert lower_hdrs.get("authorization") == f"Bearer {expected_token}"
        for hdr_name in lower_hdrs:
            assert not hdr_name.startswith("x-remote-user-"), (
                f"Forbidden Ingress header leaked on :8097: {hdr_name}"
            )
            assert hdr_name != "x-ingress-path", "Forbidden X-Ingress-Path leaked on :8097"


def _seed_companion_household(bundle: dict[str, Any]) -> dict[str, str]:
    """Seed a complete household, vaulted :8097 token, bills, ledger, calendar, chores & supplies."""
    registry: ServiceRegistry = bundle["registry"]
    registry.vault.create_secret(
        category="core_integration",
        label="Phase 2 HACS Companion Test Token",
        plaintext_value=CORE_TOKEN,
        secret_id="sec_core_hacs_test",
    )

    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    future_start = (now + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future_end = (now + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    all_day_date = (now + timedelta(days=2)).strftime("%Y-%m-%d")

    alice_id = "res_alice_hacs"
    bob_id = "res_bob_hacs"
    gia_id = "res_gia_hacs"

    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO house_settings (
                house_id, house_name, default_currency, timezone, vacancy_policy,
                kitty_low_threshold_cents, created_at, updated_at
            ) VALUES (
                'default', '14 Jacaranda Ave', 'AUD', 'Australia/Brisbane',
                'absorb_by_active', 2000, ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO rooms (id, house_id, name, weight_milli, created_at, updated_at)
            VALUES
                ('room_1', 'default', 'Master', 1000, ?, ?),
                ('room_2', 'default', 'Garden Room', 1000, ?, ?);
            """,
            (now_iso, now_iso, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name, role, is_active,
                created_at, updated_at
            ) VALUES
                (?, 'default', 'ha-owner-1', 'Alice', 'Alice Owner', 'admin', 1, ?, ?),
                (?, 'default', 'ha-member-1', 'Bob', 'Bob Member', 'member', 1, ?, ?);
            """,
            (alice_id, now_iso, now_iso, bob_id, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name, role, is_active,
                expires_at, created_at, updated_at
            ) VALUES (?, 'default', 'ha-unlinked-1', 'Gia', 'Gia Guest', 'guest', 1, ?, ?, ?);
            """,
            (
                gia_id,
                (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            """
            INSERT INTO occupancies (
                id, house_id, resident_id, room_id, move_in_date,
                bond_amount_cents, bond_custodian, prepaid_rent_cents, created_at, updated_at
            ) VALUES
                ('occ_a', 'default', ?, 'room_1', '2026-01-01', 120000, 'statutory_authority', 0, ?, ?),
                ('occ_b', 'default', ?, 'room_2', '2026-01-01', 100000, 'statutory_authority', 0, ?, ?);
            """,
            (alice_id, now_iso, now_iso, bob_id, now_iso, now_iso),
        )

        # Approved electricity bill (for energy backfill + unpaid total + next bill due)
        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_name, category, currency, base_currency,
                fx_numerator, fx_denominator, issue_date, due_date, period_start, period_end,
                new_charges_cents, previous_balance_cents, payments_received_cents,
                adjustments_credits_cents, personal_excluded_cents, tax_cents, total_amount_due_cents,
                meter_read_type, payment_method, extraction_tier, confidence_score,
                validation_status, status, usage_quantity, usage_unit, created_at, updated_at
            ) VALUES (
                'bill_elec_q1', 'default', 'Origin Energy', 'electricity', 'AUD', 'AUD',
                1, 1, '2026-04-02', '2026-04-28', '2026-01-01', '2026-01-10',
                14092, 0, 0, 0, 0, 1281, 14092,
                'actual', 'manual', 'template', 0.99, 'PASS', 'PARTIALLY_PAID',
                420.5, 'kWh', ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO bill_splits (
                id, bill_id, target_type, resident_id, share_cents, paid_cents, status, created_at, updated_at
            ) VALUES
                ('bs_a', 'bill_elec_q1', 'RESIDENT', ?, 7046, 7046, 'PAID', ?, ?),
                ('bs_b', 'bill_elec_q1', 'RESIDENT', ?, 7046, 0, 'OPEN', ?, ?);
            """,
            (alice_id, now_iso, now_iso, bob_id, now_iso, now_iso),
        )
        # Approved water bill (for multi-category energy backfill)
        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_name, category, currency, base_currency,
                fx_numerator, fx_denominator, issue_date, due_date, period_start, period_end,
                new_charges_cents, previous_balance_cents, payments_received_cents,
                adjustments_credits_cents, personal_excluded_cents, tax_cents, total_amount_due_cents,
                meter_read_type, payment_method, extraction_tier, confidence_score,
                validation_status, status, usage_quantity, usage_unit, created_at, updated_at
            ) VALUES (
                'bill_water_q1', 'default', 'Urban Utilities', 'water', 'AUD', 'AUD',
                1, 1, '2026-04-05', '2026-05-15', '2026-02-01', '2026-02-05',
                8500, 0, 0, 0, 0, 0, 8500,
                'actual', 'manual', 'template', 0.97, 'PASS', 'PAID',
                18.0, 'kL', ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        # Draft bill awaiting review
        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_name, category, currency, base_currency,
                fx_numerator, fx_denominator, issue_date, due_date,
                new_charges_cents, previous_balance_cents, payments_received_cents,
                adjustments_credits_cents, personal_excluded_cents, tax_cents, total_amount_due_cents,
                meter_read_type, payment_method, extraction_tier, confidence_score,
                validation_status, status, created_at, updated_at
            ) VALUES (
                'bill_review_1', 'default', 'Aussie Broadband', 'internet', 'AUD', 'AUD',
                1, 1, '2026-04-10', '2026-04-25',
                9900, 0, 0, 0, 0, 900, 9900,
                'not_applicable', 'manual', 'template', 0.82, 'WARN', 'NEEDS_REVIEW', ?, ?
            );
            """,
            (now_iso, now_iso),
        )

        # Sealed double-entry ledger lines so Bob owes A$70.46, House Pool has A$70.46, Kitty has A$50.00
        ledger = LedgerService(registry=registry)
        ledger._post_entry_in_tx(
            conn,
            house_id="default",
            entry_type="BILL_POST",
            currency="AUD",
            effective_date="2026-04-02",
            created_by_ha_user_id="ha-owner-1",
            auth_channel="ingress",
            memo="Origin Energy Q1 split",
            idempotency_key="idem_hacs_bill_post",
            bill_id="bill_elec_q1",
            lines=[
                LedgerLineInput(account_code="5010", debit_cents=14092),
                LedgerLineInput(account_code="2010", credit_cents=14092),
                LedgerLineInput(account_code="1100", resident_id=alice_id, debit_cents=7046),
                LedgerLineInput(account_code="1100", resident_id=bob_id, debit_cents=7046),
                LedgerLineInput(account_code="4900", credit_cents=14092),
            ],
        )
        ledger._post_entry_in_tx(
            conn,
            house_id="default",
            entry_type="PAYMENT_INFLOW",
            currency="AUD",
            effective_date="2026-04-03",
            created_by_ha_user_id="ha-owner-1",
            auth_channel="ingress",
            memo="Alice paid Origin Energy share",
            idempotency_key="idem_hacs_alice_pmt",
            lines=[
                LedgerLineInput(account_code="1010", debit_cents=7046),
                LedgerLineInput(account_code="1100", resident_id=alice_id, credit_cents=7046),
            ],
        )
        ledger._post_entry_in_tx(
            conn,
            house_id="default",
            entry_type="KITTY_CONTRIBUTION",
            currency="AUD",
            effective_date="2026-04-03",
            created_by_ha_user_id="ha-owner-1",
            auth_channel="ingress",
            memo="Initial house kitty",
            idempotency_key="idem_hacs_kitty",
            lines=[
                LedgerLineInput(account_code="1020", debit_cents=5000),
                LedgerLineInput(account_code="3020", credit_cents=5000),
            ],
        )

        # House calendar events (timed + all-day)
        conn.execute(
            """
            INSERT INTO house_calendar_events (
                id, house_id, title, description, event_type, starts_at, ends_at,
                all_day, visibility, created_by_resident_id, created_at, updated_at
            ) VALUES
                ('cal_bins_1', 'default', 'Bin Night — Yellow & Red', 'Kerbside by 8pm',
                 'bin_night', ?, ?, 0, 'HOUSE', ?, ?, ?),
                ('cal_insp_1', 'default', 'Routine Inspection', 'Property manager visit',
                 'routine_inspection', ?, ?, 1, 'HOUSE', ?, ?, ?);
            """,
            (
                future_start,
                future_end,
                alice_id,
                now_iso,
                now_iso,
                f"{all_day_date}T00:00:00Z",
                f"{all_day_date}T23:59:59Z",
                alice_id,
                now_iso,
                now_iso,
            ),
        )

        # Shared supplies (NEEDED + IN_STOCK)
        conn.execute(
            """
            INSERT INTO consumables (
                id, house_id, name, brand_note, quantity, unit, preferred_store,
                status, created_at, updated_at
            ) VALUES
                ('cons_needed_1', 'default', 'Oat Milk', 'Oatly Barista', 2.0, 'L', 'Woolworths',
                 'NEEDED', ?, ?),
                ('cons_stock_1', 'default', 'Dishwashing Liquid', 'Morning Fresh', 1.0, 'bottle', 'Coles',
                 'IN_STOCK', ?, ?);
            """,
            (now_iso, now_iso, now_iso, now_iso),
        )

        # Open chore occurrence for Assist complete_chore
        conn.execute(
            """
            INSERT INTO chores (
                id, house_id, name, assignment_mode, effort_points, is_active, created_at, updated_at
            ) VALUES ('ch_bins', 'default', 'Take Out Bins', 'round_robin', 2, 1, ?, ?);
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO chore_assignments (
                id, chore_id, assigned_resident_id, due_at, effort_points_snapshot,
                status, created_at, updated_at
            ) VALUES ('occ_bins_1', 'ch_bins', ?, ?, 2, 'DUE', ?, ?);
            """,
            (bob_id, future_start, now_iso, now_iso),
        )

    return {"alice": alice_id, "bob": bob_id, "gia": gia_id}


# -----------------------------------------------------------------------------
# 1. Static Manifest, HACS Metadata, Translations & Services Validation
# -----------------------------------------------------------------------------
def test_hacs_and_integration_manifests_translations_and_services() -> None:
    assert HACS_JSON_PATH.is_file(), "hacs.json must exist at repository root"
    hacs_data = json.loads(HACS_JSON_PATH.read_text(encoding="utf-8"))
    assert hacs_data["name"] == "ShareHouse Companion"
    assert hacs_data["homeassistant"] == "2026.2.0"

    manifest_path = INTEGRATION_DIR / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["domain"] == "sharehouse"
    assert manifest["config_flow"] is True
    assert manifest["iot_class"] == "local_polling"
    assert manifest["requirements"] == []
    assert manifest["version"] == "1.2.0"
    assert manifest["codeowners"] == ["@belikh"]

    # Hassfest key ordering: domain, name, then alphabetical
    keys = list(manifest.keys())
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])

    strings = json.loads((INTEGRATION_DIR / "strings.json").read_text(encoding="utf-8"))
    en_trans = json.loads(
        (INTEGRATION_DIR / "translations" / "en.json").read_text(encoding="utf-8")
    )
    assert strings == en_trans
    for step_id in ("user", "hassio_confirm", "reauth_confirm"):
        assert step_id in strings["config"]["step"]
    for err_key in (
        "cannot_connect",
        "invalid_auth",
        "vault_locked",
        "invalid_response",
        "unknown",
    ):
        assert err_key in strings["config"]["error"]
    for abort_key in ("already_configured", "missing_token", "reauth_successful"):
        assert abort_key in strings["config"]["abort"]
    assert "import_energy_backfill" in strings["services"]

    # Verify Australian English spelling in translations
    raw_en = json.dumps(en_trans).lower()
    for us_word in ("authorization", "unauthorized", "synchronize", "synchronization", "color"):
        assert us_word not in raw_en, f"American English spelling {us_word!r} found in en.json"

    services = yaml.safe_load((INTEGRATION_DIR / "services.yaml").read_text(encoding="utf-8"))
    assert "import_energy_backfill" in services
    svc_fields = services["import_energy_backfill"]["fields"]
    assert {"since_date", "category", "entry_id"}.issubset(svc_fields.keys())


# -----------------------------------------------------------------------------
# 2. API Client Auth Headers, Zero X-Remote-User-* & Error Mapping
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_api_client_bearer_auth_zero_ingress_headers_and_errors(
    runtime_bundle: dict[str, Any],
) -> None:
    _seed_companion_household(runtime_bundle)
    from custom_components.sharehouse.api import (
        ShareHouseApiClient,
        ShareHouseAuthError,
        ShareHouseConnectionError,
    )

    session = _AsgiAiohttpSession(runtime_bundle["core_app"], client_addr=CORE_CLIENT)
    client = ShareHouseApiClient(
        session=session,
        host="d49a5b82-sharehouse",
        port=8097,
        token=CORE_TOKEN,
    )

    bootstrap = await client.async_get_bootstrap()
    assert bootstrap["app_slug"] == "sharehouse"
    assert bootstrap["repo_slug_id"] == "d49a5b82_sharehouse"
    assert bootstrap["default_currency"] == "AUD"
    assert bootstrap["resident_count"] == 3
    _assert_strict_bearer_headers_only(session.recorded_requests, CORE_TOKEN)

    # Defensive rejection if caller tries to pass X-Remote-User-* or X-Ingress-Path
    for forbidden_hdr in (
        "X-Remote-User-Id",
        "x-remote-user-name",
        "X-Remote-User-Display-Name",
        "X-Ingress-Path",
    ):
        with pytest.raises(ValueError, match="forbidden"):
            client._build_headers({forbidden_hdr: "spoofed-value"})

    # Invalid backfill category and empty ha_user_id rejected client-side
    with pytest.raises(ValueError, match="Invalid energy backfill category"):
        await client.async_get_energy_backfill(category="internet")
    with pytest.raises(ValueError, match="ha_user_id"):
        await client.async_assist_query(intent="who_owes_money", ha_user_id="   ")

    # Wrong Bearer token -> ShareHouseAuthError (401)
    bad_token_client = ShareHouseApiClient(
        session=session,
        host="d49a5b82-sharehouse",
        port=8097,
        token="wrong-token",
    )
    with pytest.raises(ShareHouseAuthError) as exc_401:
        await bad_token_client.async_get_bootstrap()
    assert exc_401.value.status_code == 401

    # Wrong peer IP (Supervisor Ingress IP 172.30.32.2 rejected by :8097) -> ShareHouseAuthError (403)
    wrong_ip_session = _AsgiAiohttpSession(runtime_bundle["core_app"], client_addr=INGRESS_CLIENT)
    wrong_ip_client = ShareHouseApiClient(
        session=wrong_ip_session,
        host="d49a5b82-sharehouse",
        port=8097,
        token=CORE_TOKEN,
    )
    with pytest.raises(ShareHouseAuthError) as exc_ip:
        await wrong_ip_client.async_get_bootstrap()
    assert exc_ip.value.status_code == 403
    assert exc_ip.value.error_code == "core_ip_rejected"

    # Connection error mapped to ShareHouseConnectionError
    import aiohttp

    broken_session = _AsgiAiohttpSession(
        runtime_bundle["core_app"],
        fail_with=aiohttp.ClientError("connection refused"),
    )
    broken_client = ShareHouseApiClient(
        session=broken_session,
        host="d49a5b82-sharehouse",
        port=8097,
        token=CORE_TOKEN,
    )
    with pytest.raises(ShareHouseConnectionError):
        await broken_client.async_get_bootstrap()


# -----------------------------------------------------------------------------
# 3. Config Flow: User Step, Hassio Discovery & Reauth against Live :8097
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_config_flow_user_hassio_discovery_and_reauth(
    runtime_bundle: dict[str, Any],
) -> None:
    _seed_companion_household(runtime_bundle)
    from custom_components.sharehouse.config_flow import ShareHouseConfigFlow
    from custom_components.sharehouse.const import CONF_HOST, CONF_PORT, CONF_TOKEN
    from homeassistant.config_entries import AbortFlow
    from homeassistant.helpers.service_info.hassio import HassioServiceInfo

    session = _AsgiAiohttpSession(runtime_bundle["core_app"], client_addr=CORE_CLIENT)
    hass = _FakeHass(session=session)

    # 1. Manual user flow: form, auth error, then success
    flow = ShareHouseConfigFlow()
    flow.hass = hass
    flow.context = {}

    form = await flow.async_step_user(None)
    assert form["type"] == "form"
    assert form["step_id"] == "user"

    bad_auth = await flow.async_step_user(
        {CONF_HOST: "d49a5b82-sharehouse", CONF_PORT: 8097, CONF_TOKEN: "invalid"}
    )
    assert bad_auth["type"] == "form"
    assert bad_auth["errors"]["base"] == "invalid_auth"

    created = await flow.async_step_user(
        {CONF_HOST: "http://d49a5b82-sharehouse/", CONF_PORT: 8097, CONF_TOKEN: CORE_TOKEN}
    )
    assert created["type"] == "create_entry"
    assert created["data"] == {
        CONF_HOST: "d49a5b82-sharehouse",
        CONF_PORT: 8097,
        CONF_TOKEN: CORE_TOKEN,
    }
    entry = created["result"]
    assert entry.unique_id == "d49a5b82_sharehouse"

    # Duplicate manual configuration aborts
    dup_flow = ShareHouseConfigFlow()
    dup_flow.hass = hass
    dup_flow.context = {}
    with pytest.raises(AbortFlow, match="already_configured"):
        await dup_flow.async_step_user(
            {CONF_HOST: "d49a5b82-sharehouse", CONF_PORT: 8097, CONF_TOKEN: CORE_TOKEN}
        )

    # 2. Hassio discovery: updates existing entry on duplicate slug & aborts
    discovery_updates = HassioServiceInfo(
        name="ShareHouse",
        slug="d49a5b82_sharehouse",
        config={
            "host": "d49a5b82-sharehouse",
            "port": 8097,
            "base_url": "http://d49a5b82-sharehouse:8097",
            "bearer_token": CORE_TOKEN,
        },
    )
    disc_dup_flow = ShareHouseConfigFlow()
    disc_dup_flow.hass = hass
    disc_dup_flow.context = {}
    with pytest.raises(AbortFlow, match="already_configured"):
        await disc_dup_flow.async_step_hassio(discovery_updates)

    # Fresh Hassio discovery flow (missing token aborts; valid token confirms and creates entry)
    hass_fresh = _FakeHass(session=session)
    missing_tok_flow = ShareHouseConfigFlow()
    missing_tok_flow.hass = hass_fresh
    missing_tok_flow.context = {}
    aborted = await missing_tok_flow.async_step_hassio(
        HassioServiceInfo(config={"host": "d49a5b82-sharehouse", "port": 8097})
    )
    assert aborted == {"type": "abort", "reason": "missing_token"}

    disc_flow = ShareHouseConfigFlow()
    disc_flow.hass = hass_fresh
    disc_flow.context = {}
    confirm_form = await disc_flow.async_step_hassio(discovery_updates)
    assert confirm_form["type"] == "form"
    assert confirm_form["step_id"] == "hassio_confirm"
    assert confirm_form["description_placeholders"]["host"] == "d49a5b82-sharehouse"
    assert confirm_form["description_placeholders"]["port"] == "8097"

    disc_created = await disc_flow.async_step_hassio_confirm({})
    assert disc_created["type"] == "create_entry"
    assert disc_created["data"][CONF_TOKEN] == CORE_TOKEN

    # 3. Reauth flow validates replacement token live against :8097
    reauth_flow = ShareHouseConfigFlow()
    reauth_flow.hass = hass
    reauth_flow.context = {"entry_id": entry.entry_id}
    reauth_form = await reauth_flow.async_step_reauth(entry.data)
    assert reauth_form["type"] == "form"
    assert reauth_form["step_id"] == "reauth_confirm"

    reauth_bad = await reauth_flow.async_step_reauth_confirm({CONF_TOKEN: "stale-token"})
    assert reauth_bad["errors"]["base"] == "invalid_auth"

    reauth_ok = await reauth_flow.async_step_reauth_confirm({CONF_TOKEN: CORE_TOKEN})
    assert reauth_ok == {"type": "abort", "reason": "reauth_successful"}

    # Ensure no request ever leaked X-Remote-User-* headers
    for req in session.recorded_requests:
        for hdr_name in req["headers"]:
            assert not hdr_name.lower().startswith("x-remote-user-")
            assert hdr_name.lower() != "x-ingress-path"


# -----------------------------------------------------------------------------
# 4. Full Entry Setup/Unload, Coordinator, Sensors, Calendar & Todo Live on :8097
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_entry_setup_entities_calendar_todo_and_unload_live(
    runtime_bundle: dict[str, Any],
) -> None:
    ids = _seed_companion_household(runtime_bundle)
    registry: ServiceRegistry = runtime_bundle["registry"]

    from custom_components.sharehouse import async_setup_entry, async_unload_entry
    from custom_components.sharehouse.api import ShareHouseApiClient
    from custom_components.sharehouse.const import (
        CONF_HOST,
        CONF_PORT,
        CONF_TOKEN,
        DOMAIN,
        SERVICE_IMPORT_ENERGY_BACKFILL,
    )
    from custom_components.sharehouse.coordinator import ShareHouseDataUpdateCoordinator
    from homeassistant.components.todo import TodoItem, TodoItemStatus, TodoListEntityFeature
    from homeassistant.exceptions import ConfigEntryAuthFailed

    session = _AsgiAiohttpSession(runtime_bundle["core_app"], client_addr=CORE_CLIENT)
    hass = _FakeHass(session=session)
    entry = _FakeConfigEntry(
        entry_id="entry_live_1",
        data={CONF_HOST: "d49a5b82-sharehouse", CONF_PORT: 8097, CONF_TOKEN: CORE_TOKEN},
    )
    hass.config_entries.add_entry(entry)

    assert await async_setup_entry(hass, entry) is True
    assert hass.services.has_service(DOMAIN, SERVICE_IMPORT_ENERGY_BACKFILL)
    assert len(hass.registered_intents) == 4
    _assert_strict_bearer_headers_only(session.recorded_requests, CORE_TOKEN)

    # Verify household summary + per-resident balance sensors
    sensors = hass.config_entries.entities_by_platform["sensor"]
    by_uid = {s.unique_id: s for s in sensors}

    assert by_uid["d49a5b82_sharehouse_total_unpaid_bills"].native_value == Decimal("70.46")
    assert by_uid["d49a5b82_sharehouse_total_unpaid_bills"].native_unit_of_measurement == "AUD"
    assert (
        by_uid["d49a5b82_sharehouse_total_unpaid_bills"].extra_state_attributes[
            "total_unpaid_cents"
        ]
        == 7046
    )
    assert by_uid["d49a5b82_sharehouse_bills_awaiting_review"].native_value == 1
    assert by_uid["d49a5b82_sharehouse_virtual_house_pool"].native_value == Decimal("70.46")
    assert by_uid["d49a5b82_sharehouse_house_kitty"].native_value == Decimal("50.00")
    assert by_uid["d49a5b82_sharehouse_active_residents"].native_value == 3
    assert by_uid["d49a5b82_sharehouse_next_bill_due"].native_value == date(2026, 4, 28)
    assert (
        by_uid["d49a5b82_sharehouse_next_bill_due"].extra_state_attributes["vendor_name"]
        == "Origin Energy"
    )

    bob_uid = f"d49a5b82_sharehouse_resident_{ids['bob']}_net_balance"
    alice_uid = f"d49a5b82_sharehouse_resident_{ids['alice']}_net_balance"
    assert bob_uid in by_uid
    assert alice_uid in by_uid
    bob_sensor = by_uid[bob_uid]
    assert bob_sensor.native_value == Decimal("70.46")
    assert bob_sensor.native_unit_of_measurement == "AUD"
    assert bob_sensor.extra_state_attributes["operational_receivable_cents"] == 7046
    assert bob_sensor.extra_state_attributes["bond_held_cents"] == 100000
    assert bob_sensor.device_info["via_device"] == (DOMAIN, "d49a5b82_sharehouse")
    assert by_uid[alice_uid].native_value == Decimal("0")

    # Dynamically add a new resident and verify coordinator listener creates their sensor
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, display_name, full_name, role, is_active, created_at, updated_at
            ) VALUES ('res_charlie_hacs', 'default', 'Charlie', 'Charlie New', 'member', 1, ?, ?);
            """,
            (now_iso, now_iso),
        )
    await entry.runtime_data.coordinator.async_request_refresh()
    updated_uids = {s.unique_id for s in hass.config_entries.entities_by_platform["sensor"]}
    assert "d49a5b82_sharehouse_resident_res_charlie_hacs_net_balance" in updated_uids

    # Verify House Calendar entity
    calendars = hass.config_entries.entities_by_platform["calendar"]
    assert len(calendars) == 1
    cal_entity = calendars[0]
    assert cal_entity.unique_id == "d49a5b82_sharehouse_house_calendar"
    next_ev = cal_entity.event
    assert next_ev is not None
    assert next_ev.summary == "Bin Night — Yellow & Red"

    window_events = await cal_entity.async_get_events(
        hass,
        datetime.now(UTC) - timedelta(days=1),
        datetime.now(UTC) + timedelta(days=7),
    )
    assert len(window_events) == 2
    assert window_events[0].summary == "Bin Night — Yellow & Red"
    assert isinstance(window_events[0].start, datetime)
    assert window_events[1].summary == "Routine Inspection"
    assert isinstance(window_events[1].start, date)
    assert not isinstance(window_events[1].start, datetime)
    assert window_events[1].end > window_events[1].start

    # Verify Supplies To-Do entity (todo.sharehouse_supplies)
    todos = hass.config_entries.entities_by_platform["todo"]
    assert len(todos) == 1
    todo_entity = todos[0]
    assert todo_entity.unique_id == "d49a5b82_sharehouse_supplies"
    assert todo_entity.supported_features & TodoListEntityFeature.CREATE_TODO_ITEM
    items_by_summary = {it.summary: it for it in todo_entity.todo_items}
    assert items_by_summary["Oat Milk"].status == TodoItemStatus.NEEDS_ACTION
    assert "Oatly Barista" in (items_by_summary["Oat Milk"].description or "")
    assert items_by_summary["Dishwashing Liquid"].status == TodoItemStatus.COMPLETED

    # Create a new supply item live through POST /api/v1/consumables on :8097
    await todo_entity.async_create_todo_item(
        TodoItem(summary="Dishwasher Tablets", description="Finish Quantum")
    )
    refreshed_summaries = {it.summary for it in todo_entity.todo_items}
    assert "Dishwasher Tablets" in refreshed_summaries

    # Coordinator with invalid token raises ConfigEntryAuthFailed
    bad_coord = ShareHouseDataUpdateCoordinator(
        hass,
        ShareHouseApiClient(session=session, host="d49a5b82-sharehouse", port=8097, token="bad"),
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await bad_coord.async_refresh()

    # Unload cleans up hass.data and removes service
    assert await async_unload_entry(hass, entry) is True
    assert not hass.services.has_service(DOMAIN, SERVICE_IMPORT_ENERGY_BACKFILL)
    assert entry.entry_id not in hass.data[DOMAIN]


# -----------------------------------------------------------------------------
# 5. Assist Intents & Caller ha_user_id RBAC Forwarding Live against :8097
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_assist_intents_rbac_forwarding_live(
    runtime_bundle: dict[str, Any],
) -> None:
    _seed_companion_household(runtime_bundle)
    registry: ServiceRegistry = runtime_bundle["registry"]

    from custom_components.sharehouse import async_setup_entry
    from custom_components.sharehouse.const import (
        CONF_HOST,
        CONF_PORT,
        CONF_TOKEN,
        INTENT_ADD_SUPPLY,
        INTENT_COMPLETE_CHORE,
        INTENT_NEXT_BILL_DUE,
        INTENT_WHO_OWES_MONEY,
    )
    from homeassistant.helpers import intent as ha_intent

    session = _AsgiAiohttpSession(runtime_bundle["core_app"], client_addr=CORE_CLIENT)
    hass = _FakeHass(session=session)
    entry = _FakeConfigEntry(
        entry_id="entry_assist_1",
        data={CONF_HOST: "d49a5b82-sharehouse", CONF_PORT: 8097, CONF_TOKEN: CORE_TOKEN},
    )
    hass.config_entries.add_entry(entry)
    assert await async_setup_entry(hass, entry) is True
    session.recorded_requests.clear()

    def _make_intent(
        intent_type: str,
        user_id: str | None,
        slots: dict[str, Any] | None = None,
    ) -> Any:
        return ha_intent.Intent(
            hass=hass,
            platform="sharehouse",
            intent_type=intent_type,
            slots=slots or {},
            context=types.SimpleNamespace(user_id=user_id),
        )

    # 1. Missing ha_user_id fails closed locally with zero HTTP traffic
    with pytest.raises(ha_intent.IntentHandleError) as exc_missing:
        await hass.registered_intents[INTENT_WHO_OWES_MONEY].async_handle(
            _make_intent(INTENT_WHO_OWES_MONEY, None)
        )
    assert exc_missing.value.error_code == "missing_user_id"
    assert session.recorded_requests == []

    # 2. Guest caller blocked by :8097 RBAC on financial intent (403 forbidden_role)
    with pytest.raises(ha_intent.IntentHandleError) as exc_guest:
        await hass.registered_intents[INTENT_WHO_OWES_MONEY].async_handle(
            _make_intent(INTENT_WHO_OWES_MONEY, "ha-unlinked-1")
        )
    assert exc_guest.value.error_code == "forbidden_role"

    # 3. Unmapped HA user fails closed (403 resident_not_linked)
    with pytest.raises(ha_intent.IntentHandleError) as exc_unlinked:
        await hass.registered_intents[INTENT_NEXT_BILL_DUE].async_handle(
            _make_intent(INTENT_NEXT_BILL_DUE, "ha-unknown-uuid-999")
        )
    assert exc_unlinked.value.error_code == "resident_not_linked"

    # 4. Member executes who_owes_money -> returns Bob's A$70.46 balance
    bal_resp = await hass.registered_intents[INTENT_WHO_OWES_MONEY].async_handle(
        _make_intent(INTENT_WHO_OWES_MONEY, "ha-member-1")
    )
    assert "Bob owes AUD 70.46" in bal_resp.speech["plain"]["speech"]

    # 5. Member executes next_bill_due -> returns Origin Energy
    bill_resp = await hass.registered_intents[INTENT_NEXT_BILL_DUE].async_handle(
        _make_intent(INTENT_NEXT_BILL_DUE, "ha-member-1")
    )
    assert "Origin Energy" in bill_resp.speech["plain"]["speech"]
    assert "2026-04-28" in bill_resp.speech["plain"]["speech"]

    # 6. Member executes complete_chore -> marks occurrence COMPLETED in SQLite
    chore_resp = await hass.registered_intents[INTENT_COMPLETE_CHORE].async_handle(
        _make_intent(
            INTENT_COMPLETE_CHORE,
            "ha-member-1",
            slots={"chore_name": {"value": "Bins"}},
        )
    )
    assert "Take Out Bins" in chore_resp.speech["plain"]["speech"]
    with registry.db.raw_connection() as conn:
        occ = conn.execute(
            "SELECT status FROM chore_assignments WHERE id = 'occ_bins_1';"
        ).fetchone()
        assert occ is not None and occ["status"] == "COMPLETED"

    # 7. Member executes add_supply -> creates consumable in SQLite
    supply_resp = await hass.registered_intents[INTENT_ADD_SUPPLY].async_handle(
        _make_intent(
            INTENT_ADD_SUPPLY,
            "ha-member-1",
            slots={"item": {"value": "Laundry Liquid"}},
        )
    )
    assert "Laundry Liquid" in supply_resp.speech["plain"]["speech"]
    with registry.db.raw_connection() as conn:
        cons = conn.execute(
            "SELECT name, status FROM consumables WHERE name = 'Laundry Liquid';"
        ).fetchone()
        assert cons is not None and cons["status"] == "NEEDED"

    # Verify every single outbound request used Bearer auth and zero X-Remote-User-* headers
    _assert_strict_bearer_headers_only(session.recorded_requests, CORE_TOKEN)


# -----------------------------------------------------------------------------
# 6. Energy Backfill Service & Recorder Statistics Payload Handling Live on :8097
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_energy_backfill_service_and_recorder_statistics_live(
    runtime_bundle: dict[str, Any],
) -> None:
    _seed_companion_household(runtime_bundle)

    from custom_components.sharehouse import async_setup_entry
    from custom_components.sharehouse.const import (
        CONF_HOST,
        CONF_PORT,
        CONF_TOKEN,
        DOMAIN,
        SERVICE_IMPORT_ENERGY_BACKFILL,
    )
    from homeassistant.exceptions import ServiceValidationError

    session = _AsgiAiohttpSession(runtime_bundle["core_app"], client_addr=CORE_CLIENT)
    hass = _FakeHass(session=session, components={"recorder"})
    entry = _FakeConfigEntry(
        entry_id="entry_energy_1",
        data={CONF_HOST: "d49a5b82-sharehouse", CONF_PORT: 8097, CONF_TOKEN: CORE_TOKEN},
    )
    hass.config_entries.add_entry(entry)
    assert await async_setup_entry(hass, entry) is True

    # 1. Full backfill imports electricity (10 days) + water (5 days) consumption & cost
    result = await hass.services.async_call(
        DOMAIN,
        SERVICE_IMPORT_ENERGY_BACKFILL,
        {},
        return_response=True,
    )
    assert result["recorder_available"] is True
    assert result["imported_bills"] == 2
    assert result["series_imported"] == 4
    assert set(result["statistic_ids"]) == {
        "sharehouse:electricity_consumption",
        "sharehouse:electricity_cost",
        "sharehouse:water_consumption",
        "sharehouse:water_cost",
    }

    calls_by_id = {
        meta["statistic_id"]: (meta, pts) for meta, pts in hass.external_statistics_calls
    }

    # Electricity consumption: 10 UTC midnight points strictly within 2026-01-01..2026-01-10
    elec_meta, elec_pts = calls_by_id["sharehouse:electricity_consumption"]
    assert elec_meta["source"] == "sharehouse"
    assert elec_meta["unit_of_measurement"] == "kWh"
    assert elec_meta["unit_class"] == "energy"
    assert elec_meta["mean_type"] == 0
    assert elec_meta["has_sum"] is True
    assert len(elec_pts) == 10
    assert elec_pts[0]["start"] == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    assert elec_pts[-1]["start"] == datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
    assert all(p["start"].minute == 0 and p["start"].second == 0 for p in elec_pts)
    assert pytest.approx(elec_pts[-1]["sum"], abs=1e-6) == 420.5

    # Electricity cost: exact conservation of 14092 cents = A$140.92 with zero rounding drift
    cost_meta, cost_pts = calls_by_id["sharehouse:electricity_cost"]
    assert cost_meta["unit_of_measurement"] == "AUD"
    assert cost_meta["unit_class"] is None
    assert len(cost_pts) == 10
    assert cost_pts[-1]["sum"] == pytest.approx(140.92, abs=1e-9)

    # Water consumption: volume unit_class
    water_meta, water_pts = calls_by_id["sharehouse:water_consumption"]
    assert water_meta["unit_of_measurement"] == "kL"
    assert water_meta["unit_class"] == "volume"
    assert len(water_pts) == 5
    assert pytest.approx(water_pts[-1]["sum"], abs=1e-6) == 18.0

    # 2. Filtered backfill (category=water, since_date=2026-02-01)
    hass.external_statistics_calls.clear()
    filtered = await hass.services.async_call(
        DOMAIN,
        SERVICE_IMPORT_ENERGY_BACKFILL,
        {"category": "water", "since_date": "2026-02-01"},
        return_response=True,
    )
    assert filtered["imported_bills"] == 1
    assert filtered["series_imported"] == 2
    assert set(filtered["statistic_ids"]) == {
        "sharehouse:water_consumption",
        "sharehouse:water_cost",
    }

    # 3. Invalid since_date raises ServiceValidationError
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_IMPORT_ENERGY_BACKFILL,
            {"since_date": "not-a-date"},
            return_response=True,
        )

    # 4. Graceful handling when recorder component is absent
    hass_no_rec = _FakeHass(session=session, components=set())
    entry_nr = _FakeConfigEntry(
        entry_id="entry_no_rec",
        data={CONF_HOST: "d49a5b82-sharehouse", CONF_PORT: 8097, CONF_TOKEN: CORE_TOKEN},
    )
    hass_no_rec.config_entries.add_entry(entry_nr)
    assert await async_setup_entry(hass_no_rec, entry_nr) is True
    no_rec_result = await hass_no_rec.services.async_call(
        DOMAIN,
        SERVICE_IMPORT_ENERGY_BACKFILL,
        {},
        return_response=True,
    )
    assert no_rec_result["recorder_available"] is False
    assert no_rec_result["imported_bills"] == 2
    assert no_rec_result["series_imported"] == 0
    assert hass_no_rec.external_statistics_calls == []

    _assert_strict_bearer_headers_only(session.recorded_requests, CORE_TOKEN)


# -----------------------------------------------------------------------------
# 7. Edge Cases: Vault Locked (423), Overlapping Backfill & Chore/Health API
# -----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_edge_cases_vault_locked_overlapping_backfill_and_core_endpoints(
    runtime_bundle: dict[str, Any],
) -> None:
    ids = _seed_companion_household(runtime_bundle)
    registry: ServiceRegistry = runtime_bundle["registry"]

    import aiohttp
    from custom_components.sharehouse import build_energy_backfill_series
    from custom_components.sharehouse.api import (
        ShareHouseApiClient,
        ShareHouseVaultLockedError,
    )
    from custom_components.sharehouse.config_flow import ShareHouseConfigFlow
    from custom_components.sharehouse.const import CONF_HOST, CONF_PORT, CONF_TOKEN
    from custom_components.sharehouse.coordinator import ShareHouseDataUpdateCoordinator
    from custom_components.sharehouse.todo import ShareHouseSuppliesTodoEntity
    from homeassistant.components.todo import TodoItem
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.update_coordinator import UpdateFailed

    # 1. Live :8097 health, chores list, and chore completion endpoints
    session = _AsgiAiohttpSession(runtime_bundle["core_app"], client_addr=CORE_CLIENT)
    client = ShareHouseApiClient(
        session=session,
        host="d49a5b82-sharehouse",
        port=8097,
        token=CORE_TOKEN,
    )
    health = await client.async_health()
    assert health.get("status") == "ok"
    chores = await client.async_get_chores()
    assert len(chores) == 1
    assert chores[0]["name"] == "Take Out Bins"
    completed = await client.async_complete_chore_occurrence(
        "occ_bins_1",
        completed_by_resident_id=ids["bob"],
        channel="assist",
    )
    assert completed["status"] == "COMPLETED"
    _assert_strict_bearer_headers_only(session.recorded_requests, CORE_TOKEN)

    # 2. Empty supply item summary raises HomeAssistantError without hitting backend
    hass_todo = _FakeHass(session=session)
    coord = ShareHouseDataUpdateCoordinator(hass_todo, client)
    await coord.async_refresh()
    todo_entity = ShareHouseSuppliesTodoEntity(coord)
    with pytest.raises(HomeAssistantError, match="must not be empty"):
        await todo_entity.async_create_todo_item(TodoItem(summary="   "))

    # 3. Vault locked (423) surfaced cleanly in API client, config flow, and coordinator
    registry.vault._dek = None  # Simulate locked passphrase-KEK vault
    with pytest.raises(ShareHouseVaultLockedError) as exc_423:
        await client.async_get_bootstrap()
    assert exc_423.value.status_code == 423

    flow_locked = ShareHouseConfigFlow()
    flow_locked.hass = _FakeHass(session=session)
    flow_locked.context = {}
    locked_form = await flow_locked.async_step_user(
        {CONF_HOST: "d49a5b82-sharehouse", CONF_PORT: 8097, CONF_TOKEN: CORE_TOKEN}
    )
    assert locked_form["errors"]["base"] == "vault_locked"

    with pytest.raises(UpdateFailed):
        await coord.async_refresh()

    # 4. Connection failure in config flow returns cannot_connect
    offline_session = _AsgiAiohttpSession(
        runtime_bundle["core_app"],
        fail_with=aiohttp.ClientError("host unreachable"),
    )
    flow_offline = ShareHouseConfigFlow()
    flow_offline.hass = _FakeHass(session=offline_session)
    flow_offline.context = {}
    offline_form = await flow_offline.async_step_user(
        {CONF_HOST: "d49a5b82-sharehouse", CONF_PORT: 8097, CONF_TOKEN: CORE_TOKEN}
    )
    assert offline_form["errors"]["base"] == "cannot_connect"

    # 5. Overlapping billing intervals merge cleanly without duplicate UTC timestamps
    overlapping_bills = [
        {
            "bill_id": "b1",
            "category": "electricity",
            "period_start": "2026-03-01",
            "period_end": "2026-03-03",
            "new_charges_cents": 100,
            "currency": "AUD",
            "meter_read_type": "actual",
            "usage": {"quantity": 30.0, "unit": "kWh"},
        },
        {
            "bill_id": "b2",
            "category": "electricity",
            "period_start": "2026-03-03",
            "period_end": "2026-03-04",
            "new_charges_cents": 50,
            "currency": "AUD",
            "meter_read_type": "actual",
            "usage": {"quantity": 20.0, "unit": "kWh"},
        },
    ]
    series = build_energy_backfill_series(overlapping_bills)
    series_map = {meta["statistic_id"]: pts for meta, pts in series}
    elec_pts = series_map["sharehouse:electricity_consumption"]
    cost_pts = series_map["sharehouse:electricity_cost"]
    assert len(elec_pts) == 4  # 2026-03-01..2026-03-04 unique timestamps
    assert len({p["start"] for p in elec_pts}) == 4
    assert elec_pts[-1]["sum"] == pytest.approx(50.0, abs=1e-6)
    assert cost_pts[-1]["sum"] == pytest.approx(1.50, abs=1e-9)
