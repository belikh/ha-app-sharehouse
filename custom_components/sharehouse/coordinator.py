"""DataUpdateCoordinator polling ShareHouse :8097 integration endpoints."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    ShareHouseApiClient,
    ShareHouseApiError,
    ShareHouseAuthError,
    ShareHouseConnectionError,
    ShareHouseVaultLockedError,
)
from .const import (
    DEFAULT_REPO_SLUG_ID,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class ShareHouseCoordinatorData:
    """Snapshot of household data polled from ShareHouse :8097."""

    bootstrap: dict[str, Any] = field(default_factory=dict)
    ledger_balances: dict[str, Any] = field(default_factory=dict)
    bills: list[dict[str, Any]] = field(default_factory=list)
    residents: list[dict[str, Any]] = field(default_factory=list)
    consumables: list[dict[str, Any]] = field(default_factory=list)
    calendar_events: list[dict[str, Any]] = field(default_factory=list)
    chore_occurrences: list[dict[str, Any]] = field(default_factory=list)


class ShareHouseDataUpdateCoordinator(DataUpdateCoordinator[ShareHouseCoordinatorData]):
    """Coordinator polling /api/v1/integration/bootstrap and companion data endpoints."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: ShareHouseApiClient,
        *,
        entry: ConfigEntry | None = None,
        scan_interval_seconds: int = DEFAULT_SCAN_INTERVAL_SECONDS,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval_seconds),
            config_entry=entry,
        )
        self.client = client

    async def _async_update_data(self) -> ShareHouseCoordinatorData:
        """Poll /api/v1/integration/bootstrap and household state from :8097."""
        try:
            bootstrap = await self.client.async_get_bootstrap()
            (
                ledger_balances,
                bills_response,
                residents,
                consumables,
                calendar_events,
                chore_occurrences,
            ) = await asyncio.gather(
                self.client.async_get_ledger_balances(),
                self.client.async_get_bills(limit=100),
                self.client.async_get_residents(),
                self.client.async_get_consumables(),
                self.client.async_get_calendar_events(),
                self.client.async_get_chore_occurrences(),
            )
        except ShareHouseAuthError as err:
            raise ConfigEntryAuthFailed(
                f"Authentication with ShareHouse failed: {err.message}"
            ) from err
        except (ShareHouseVaultLockedError, ShareHouseConnectionError, ShareHouseApiError) as err:
            raise UpdateFailed(f"Error communicating with ShareHouse: {err.message}") from err

        raw_bills = bills_response.get("items") if isinstance(bills_response, dict) else []
        bills = [dict(item) for item in raw_bills] if isinstance(raw_bills, list) else []

        return ShareHouseCoordinatorData(
            bootstrap=bootstrap,
            ledger_balances=ledger_balances,
            bills=bills,
            residents=residents,
            consumables=consumables,
            calendar_events=calendar_events,
            chore_occurrences=chore_occurrences,
        )

    @property
    def repo_slug_id(self) -> str:
        """Return the canonical Supervisor app slug identifier."""
        if self.data and self.data.bootstrap.get("repo_slug_id"):
            return str(self.data.bootstrap["repo_slug_id"])
        return DEFAULT_REPO_SLUG_ID

    @property
    def currency(self) -> str:
        """Return the household ISO 4217 default currency code."""
        if self.data:
            if self.data.ledger_balances.get("currency"):
                return str(self.data.ledger_balances["currency"])
            if self.data.bootstrap.get("default_currency"):
                return str(self.data.bootstrap["default_currency"])
        return "AUD"

    @property
    def hub_device_info(self) -> DeviceInfo:
        """Return DeviceInfo for the parent ShareHouse hub device."""
        slug_id = self.repo_slug_id
        return DeviceInfo(
            identifiers={(DOMAIN, slug_id)},
            name="ShareHouse",
            manufacturer="ShareHouse",
            model="ShareHouse Home Assistant App",
            configuration_url=f"homeassistant://hassio/ingress/{slug_id}",
        )

    def resident_device_info(self, resident_id: str, display_name: str) -> DeviceInfo:
        """Return child DeviceInfo for an individual resident linked via the hub."""
        slug_id = self.repo_slug_id
        return DeviceInfo(
            identifiers={(DOMAIN, f"{slug_id}_resident_{resident_id}")},
            via_device=(DOMAIN, slug_id),
            name=f"ShareHouse — {display_name}",
            manufacturer="ShareHouse",
            model="ShareHouse Resident",
        )
