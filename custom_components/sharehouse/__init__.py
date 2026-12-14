"""ShareHouse Home Assistant Phase 2 Companion Integration."""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ShareHouseApiClient, ShareHouseApiError
from .const import (
    ATTR_CATEGORY,
    ATTR_ENTRY_ID,
    ATTR_SINCE_DATE,
    BACKFILL_CATEGORIES,
    CONF_HOST,
    CONF_PORT,
    CONF_TOKEN,
    DEFAULT_PORT,
    DOMAIN,
    SERVICE_IMPORT_ENERGY_BACKFILL,
)
from .coordinator import ShareHouseDataUpdateCoordinator
from .intent import async_setup_intents

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.CALENDAR, Platform.TODO]

_ENERGY_UNITS: frozenset[str] = frozenset({"kWh", "Wh", "MWh", "MJ", "GJ"})
_VOLUME_UNITS: frozenset[str] = frozenset({"m³", "m3", "L", "kL", "CCF", "ft³"})

SERVICE_IMPORT_ENERGY_BACKFILL_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_SINCE_DATE): str,
        vol.Optional(ATTR_CATEGORY): vol.In(BACKFILL_CATEGORIES),
        vol.Optional(ATTR_ENTRY_ID): str,
    }
)


@dataclass(slots=True)
class ShareHouseRuntimeData:
    """Runtime objects owned by a loaded ShareHouse config entry."""

    client: ShareHouseApiClient
    coordinator: ShareHouseDataUpdateCoordinator


def _unit_class_for_usage_unit(unit: str) -> str | None:
    if unit in _ENERGY_UNITS:
        return "energy"
    if unit in _VOLUME_UNITS:
        return "volume"
    return None


def _date_range_inclusive(start_iso: str, end_iso: str) -> list[date]:
    start_d = date.fromisoformat(start_iso[:10])
    end_d = date.fromisoformat(end_iso[:10])
    if end_d < start_d:
        raise ValueError(f"period_end ({end_iso}) precedes period_start ({start_iso})")
    day_count = (end_d - start_d).days + 1
    return [start_d + timedelta(days=offset) for offset in range(day_count)]


def build_energy_backfill_series(
    bills: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Build HA recorder external statistics series backdated inside [period_start, period_end].

    Returns a list of ``(metadata_dict, statistic_data_dicts)`` pairs covering both
    physical usage (when present) and cost series per utility category. All timestamps
    are top-of-hour UTC datetimes strictly inside each bill's billing interval, preventing
    single-day invoice-arrival spikes in the Home Assistant Energy Dashboard.
    """
    bills_by_category: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for bill in bills:
        category = str(bill.get("category") or "")
        if category not in BACKFILL_CATEGORIES:
            continue
        if not bill.get("period_start") or not bill.get("period_end"):
            continue
        bills_by_category[category].append(bill)

    series: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []

    for category in BACKFILL_CATEGORIES:
        cat_bills = bills_by_category.get(category)
        if not cat_bills:
            continue

        cat_bills.sort(
            key=lambda b: (
                str(b["period_start"]),
                str(b["period_end"]),
                str(b.get("bill_id") or ""),
            )
        )

        # Group consumption by unit so mixed units never corrupt a single series
        usage_buckets_by_unit: dict[str, dict[date, float]] = defaultdict(
            lambda: defaultdict(float)
        )
        cost_buckets_by_currency: dict[str, dict[date, int]] = defaultdict(lambda: defaultdict(int))

        for bill in cat_bills:
            days = _date_range_inclusive(str(bill["period_start"]), str(bill["period_end"]))
            n_days = len(days)

            currency = str(bill.get("currency") or "AUD")
            total_cents = int(bill.get("new_charges_cents") or 0)
            base_cents, remainder_cents = divmod(abs(total_cents), n_days)
            sign = -1 if total_cents < 0 else 1
            for idx, day in enumerate(days):
                day_cents = sign * (base_cents + (1 if idx < remainder_cents else 0))
                cost_buckets_by_currency[currency][day] += day_cents

            usage = bill.get("usage")
            if isinstance(usage, dict) and usage.get("quantity") is not None and usage.get("unit"):
                unit = str(usage["unit"])
                qty = float(usage["quantity"])
                daily_qty = qty / n_days
                allocated = 0.0
                for idx, day in enumerate(days):
                    if idx == n_days - 1:
                        slice_qty = qty - allocated
                    else:
                        slice_qty = daily_qty
                        allocated += slice_qty
                    usage_buckets_by_unit[unit][day] += slice_qty

        for unit, day_map in sorted(usage_buckets_by_unit.items()):
            running_sum = 0.0
            points: list[dict[str, Any]] = []
            for day in sorted(day_map):
                day_val = round(day_map[day], 6)
                running_sum = round(running_sum + day_val, 6)
                points.append(
                    {
                        "start": datetime.combine(day, time.min, tzinfo=UTC),
                        "state": day_val,
                        "sum": running_sum,
                    }
                )
            if points:
                unit_suffix = "" if len(usage_buckets_by_unit) == 1 else f"_{unit.lower()}"
                series.append(
                    (
                        {
                            "source": DOMAIN,
                            "statistic_id": f"{DOMAIN}:{category}_consumption{unit_suffix}",
                            "name": f"ShareHouse {category.title()} Consumption",
                            "unit_of_measurement": unit,
                            "unit_class": _unit_class_for_usage_unit(unit),
                            "has_sum": True,
                            "mean_type": 0,
                        },
                        points,
                    )
                )

        for currency, day_cents_map in sorted(cost_buckets_by_currency.items()):
            running_cents = 0
            cost_points: list[dict[str, Any]] = []
            for day in sorted(day_cents_map):
                day_cents = day_cents_map[day]
                running_cents += day_cents
                cost_points.append(
                    {
                        "start": datetime.combine(day, time.min, tzinfo=UTC),
                        "state": day_cents / 100,
                        "sum": running_cents / 100,
                    }
                )
            if cost_points:
                cur_suffix = "" if len(cost_buckets_by_currency) == 1 else f"_{currency.lower()}"
                series.append(
                    (
                        {
                            "source": DOMAIN,
                            "statistic_id": f"{DOMAIN}:{category}_cost{cur_suffix}",
                            "name": f"ShareHouse {category.title()} Cost",
                            "unit_of_measurement": currency,
                            "unit_class": None,
                            "has_sum": True,
                            "mean_type": 0,
                        },
                        cost_points,
                    )
                )

    return series


def _load_recorder_statistics_api(hass: HomeAssistant) -> tuple[Any, Any, Any, Any] | None:
    """Import HA recorder external statistics helpers if recorder is available."""
    config = getattr(hass, "config", None)
    components = getattr(config, "components", None)
    if components is not None and "recorder" not in components:
        return None
    try:
        from homeassistant.components.recorder.models import (
            StatisticData,
            StatisticMeanType,
            StatisticMetaData,
        )
        from homeassistant.components.recorder.statistics import async_add_external_statistics
    except ImportError:
        return None
    return async_add_external_statistics, StatisticMetaData, StatisticData, StatisticMeanType


async def async_import_energy_backfill(
    hass: HomeAssistant,
    client: ShareHouseApiClient,
    *,
    since_date: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """Fetch /api/v1/integration/energy-backfill and push to HA recorder when present."""
    if since_date is not None:
        try:
            date.fromisoformat(since_date)
        except ValueError as err:
            raise ServiceValidationError(
                f"Invalid since_date {since_date!r}; expected ISO date YYYY-MM-DD."
            ) from err

    if category is not None and category not in BACKFILL_CATEGORIES:
        raise ServiceValidationError(
            f"Invalid category {category!r}; expected electricity, gas, or water."
        )

    try:
        bills = await client.async_get_energy_backfill(
            since_date=since_date,
            category=category,
        )
    except ShareHouseApiError as err:
        raise HomeAssistantError(
            f"Failed to retrieve ShareHouse energy backfill data: {err.message}"
        ) from err

    series = build_energy_backfill_series(bills)
    total_points = sum(len(points) for _meta, points in series)
    statistic_ids = [str(meta["statistic_id"]) for meta, _points in series]

    recorder_api = _load_recorder_statistics_api(hass)
    if recorder_api is None:
        _LOGGER.warning(
            "Home Assistant recorder is not loaded; skipped importing %d ShareHouse "
            "statistics points from %d utility bills.",
            total_points,
            len(bills),
        )
        return {
            "imported_bills": len(bills),
            "series_imported": 0,
            "statistics_points": total_points,
            "statistic_ids": statistic_ids,
            "recorder_available": False,
        }

    add_external_statistics, metadata_cls, data_cls, mean_type_enum = recorder_api
    mean_none = getattr(mean_type_enum, "NONE", 0)
    for meta_dict, point_dicts in series:
        metadata = metadata_cls(
            has_sum=bool(meta_dict["has_sum"]),
            mean_type=mean_none,
            name=str(meta_dict["name"]),
            source=str(meta_dict["source"]),
            statistic_id=str(meta_dict["statistic_id"]),
            unit_class=meta_dict["unit_class"],
            unit_of_measurement=str(meta_dict["unit_of_measurement"]),
        )
        stat_points = [
            data_cls(
                start=point["start"],
                state=point["state"],
                sum=point["sum"],
            )
            for point in point_dicts
        ]
        add_external_statistics(hass, metadata, stat_points)

    return {
        "imported_bills": len(bills),
        "series_imported": len(series),
        "statistics_points": total_points,
        "statistic_ids": statistic_ids,
        "recorder_available": True,
    }


def _resolve_runtime_for_service(
    hass: HomeAssistant,
    entry_id: str | None = None,
) -> ShareHouseRuntimeData:
    domain_data = hass.data.get(DOMAIN, {})
    if entry_id is not None:
        runtime = domain_data.get(entry_id)
        if isinstance(runtime, ShareHouseRuntimeData):
            return runtime
        raise ServiceValidationError(f"ShareHouse config entry {entry_id!r} is not loaded.")
    for key, value in domain_data.items():
        if not str(key).startswith("_") and isinstance(value, ShareHouseRuntimeData):
            return value
    raise HomeAssistantError("No active ShareHouse integration entry is loaded.")


def _active_entry_count(hass: HomeAssistant) -> int:
    domain_data = hass.data.get(DOMAIN, {})
    return sum(
        1
        for key, value in domain_data.items()
        if not str(key).startswith("_") and isinstance(value, ShareHouseRuntimeData)
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up ShareHouse Companion from a config entry."""
    session = async_get_clientsession(hass)
    client = ShareHouseApiClient(
        session=session,
        host=str(entry.data[CONF_HOST]),
        port=int(entry.data.get(CONF_PORT, DEFAULT_PORT)),
        token=str(entry.data[CONF_TOKEN]),
    )
    coordinator = ShareHouseDataUpdateCoordinator(hass, client, entry=entry)
    await coordinator.async_config_entry_first_refresh()

    runtime = ShareHouseRuntimeData(client=client, coordinator=coordinator)
    entry.runtime_data = runtime
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if not hass.services.has_service(DOMAIN, SERVICE_IMPORT_ENERGY_BACKFILL):

        async def _handle_import_energy_backfill(call: ServiceCall) -> ServiceResponse:
            target = _resolve_runtime_for_service(hass, call.data.get(ATTR_ENTRY_ID))
            return await async_import_energy_backfill(
                hass,
                target.client,
                since_date=call.data.get(ATTR_SINCE_DATE),
                category=call.data.get(ATTR_CATEGORY),
            )

        hass.services.async_register(
            DOMAIN,
            SERVICE_IMPORT_ENERGY_BACKFILL,
            _handle_import_energy_backfill,
            schema=SERVICE_IMPORT_ENERGY_BACKFILL_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    await async_setup_intents(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a ShareHouse Companion config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        domain_data = hass.data.get(DOMAIN)
        if isinstance(domain_data, dict):
            domain_data.pop(entry.entry_id, None)
        if _active_entry_count(hass) == 0 and hass.services.has_service(
            DOMAIN, SERVICE_IMPORT_ENERGY_BACKFILL
        ):
            hass.services.async_remove(DOMAIN, SERVICE_IMPORT_ENERGY_BACKFILL)
    return bool(unload_ok)
