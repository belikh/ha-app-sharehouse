"""Sensor platform for ShareHouse household summary and per-resident balances."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ShareHouseCoordinatorData, ShareHouseDataUpdateCoordinator

_CENT_DIVISOR = Decimal(100)


def _cents_to_decimal(cents: int) -> Decimal:
    """Convert integer minor units to an exact Decimal major currency value."""
    return Decimal(int(cents)) / _CENT_DIVISOR


def _bill_extracted(bill: dict[str, Any]) -> dict[str, Any]:
    """Return the nested extracted payload of a BillDetail dict (or the bill itself)."""
    extracted = bill.get("extracted")
    return extracted if isinstance(extracted, dict) else bill


def _compute_unpaid_bills_summary(bills: list[dict[str, Any]]) -> tuple[int, int]:
    """Return (total_unpaid_cents, unpaid_bill_count) across approved/partially paid bills."""
    total_unpaid_cents = 0
    unpaid_count = 0
    for bill in bills:
        if bill.get("status") not in {"APPROVED", "PARTIALLY_PAID"}:
            continue
        unpaid_count += 1
        extracted = _bill_extracted(bill)
        total_due = int(extracted.get("total_amount_due_cents") or 0)
        shares = bill.get("shares")
        if isinstance(shares, list):
            active_shares = [
                share
                for share in shares
                if isinstance(share, dict) and share.get("status") != "VOIDED"
            ]
            if active_shares:
                paid_cents = sum(int(share.get("paid_cents") or 0) for share in active_shares)
                total_unpaid_cents += max(0, total_due - paid_cents)
                continue
        total_unpaid_cents += max(0, total_due)
    return total_unpaid_cents, unpaid_count


def _find_next_bill_due(bills: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the earliest approved/partially paid bill with a due date."""
    candidates: list[tuple[str, dict[str, Any]]] = []
    for bill in bills:
        if bill.get("status") not in {"APPROVED", "PARTIALLY_PAID"}:
            continue
        extracted = _bill_extracted(bill)
        due_date = extracted.get("due_date")
        if isinstance(due_date, str) and len(due_date) >= 10:
            candidates.append((due_date[:10], bill))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0][1]


def _count_bills_awaiting_review(bills: list[dict[str, Any]]) -> int:
    """Count bills awaiting review in DRAFT or NEEDS_REVIEW status."""
    return sum(1 for bill in bills if bill.get("status") in {"DRAFT", "NEEDS_REVIEW"})


def _total_unpaid_value(data: ShareHouseCoordinatorData) -> Decimal:
    unpaid_cents, _count = _compute_unpaid_bills_summary(data.bills)
    return _cents_to_decimal(unpaid_cents)


def _total_unpaid_attrs(data: ShareHouseCoordinatorData) -> dict[str, Any]:
    unpaid_cents, unpaid_count = _compute_unpaid_bills_summary(data.bills)
    return {
        "total_unpaid_cents": unpaid_cents,
        "unpaid_bill_count": unpaid_count,
        "total_unpaid_vendor_payables_cents": int(
            data.ledger_balances.get("total_unpaid_vendor_payables_cents") or 0
        ),
        "currency": str(
            data.ledger_balances.get("currency") or data.bootstrap.get("default_currency") or "AUD"
        ),
    }


def _virtual_house_pool_value(data: ShareHouseCoordinatorData) -> Decimal:
    return _cents_to_decimal(int(data.ledger_balances.get("virtual_house_pool_cents") or 0))


def _virtual_house_pool_attrs(data: ShareHouseCoordinatorData) -> dict[str, Any]:
    return {
        "virtual_house_pool_cents": int(data.ledger_balances.get("virtual_house_pool_cents") or 0),
        "currency": str(
            data.ledger_balances.get("currency") or data.bootstrap.get("default_currency") or "AUD"
        ),
    }


def _house_kitty_value(data: ShareHouseCoordinatorData) -> Decimal:
    return _cents_to_decimal(int(data.ledger_balances.get("house_kitty_cents") or 0))


def _house_kitty_attrs(data: ShareHouseCoordinatorData) -> dict[str, Any]:
    return {
        "house_kitty_cents": int(data.ledger_balances.get("house_kitty_cents") or 0),
        "kitty_low": bool(data.ledger_balances.get("kitty_low", False)),
        "currency": str(
            data.ledger_balances.get("currency") or data.bootstrap.get("default_currency") or "AUD"
        ),
    }


def _next_bill_due_value(data: ShareHouseCoordinatorData) -> date | None:
    bill = _find_next_bill_due(data.bills)
    if bill is None:
        return None
    due_raw = str(_bill_extracted(bill).get("due_date") or "")[:10]
    try:
        return date.fromisoformat(due_raw)
    except ValueError:
        return None


def _next_bill_due_attrs(data: ShareHouseCoordinatorData) -> dict[str, Any]:
    bill = _find_next_bill_due(data.bills)
    if bill is None:
        return {}
    extracted = _bill_extracted(bill)
    return {
        "bill_id": str(bill.get("id") or ""),
        "vendor_name": str(extracted.get("vendor_name") or ""),
        "category": str(extracted.get("category") or ""),
        "total_amount_due_cents": int(extracted.get("total_amount_due_cents") or 0),
        "currency": str(extracted.get("currency") or ""),
    }


@dataclass(frozen=True, kw_only=True)
class ShareHouseSensorDescription(SensorEntityDescription):
    """Describe a ShareHouse household summary sensor."""

    value_fn: Callable[[ShareHouseCoordinatorData], Any]
    attrs_fn: Callable[[ShareHouseCoordinatorData], dict[str, Any]] | None = None
    is_monetary: bool = False


HOUSEHOLD_SENSOR_DESCRIPTIONS: tuple[ShareHouseSensorDescription, ...] = (
    ShareHouseSensorDescription(
        key="total_unpaid_bills",
        translation_key="total_unpaid_bills",
        name="Total Unpaid Bills",
        icon="mdi:receipt-text-outline",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        is_monetary=True,
        value_fn=_total_unpaid_value,
        attrs_fn=_total_unpaid_attrs,
    ),
    ShareHouseSensorDescription(
        key="bills_awaiting_review",
        translation_key="bills_awaiting_review",
        name="Bills Awaiting Review",
        icon="mdi:file-document-alert-outline",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _count_bills_awaiting_review(data.bills),
    ),
    ShareHouseSensorDescription(
        key="virtual_house_pool",
        translation_key="virtual_house_pool",
        name="Virtual House Pool",
        icon="mdi:bank-outline",
        device_class=SensorDeviceClass.MONETARY,
        is_monetary=True,
        value_fn=_virtual_house_pool_value,
        attrs_fn=_virtual_house_pool_attrs,
    ),
    ShareHouseSensorDescription(
        key="house_kitty",
        translation_key="house_kitty",
        name="House Kitty",
        icon="mdi:piggy-bank-outline",
        device_class=SensorDeviceClass.MONETARY,
        is_monetary=True,
        value_fn=_house_kitty_value,
        attrs_fn=_house_kitty_attrs,
    ),
    ShareHouseSensorDescription(
        key="active_residents",
        translation_key="active_residents",
        name="Active Residents",
        icon="mdi:account-group",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: int(data.bootstrap.get("resident_count") or 0),
    ),
    ShareHouseSensorDescription(
        key="next_bill_due",
        translation_key="next_bill_due",
        name="Next Bill Due",
        icon="mdi:calendar-clock",
        device_class=SensorDeviceClass.DATE,
        value_fn=_next_bill_due_value,
        attrs_fn=_next_bill_due_attrs,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up ShareHouse household summary and per-resident balance sensors."""
    runtime = getattr(entry, "runtime_data", None) or hass.data[DOMAIN][entry.entry_id]
    coordinator: ShareHouseDataUpdateCoordinator = runtime.coordinator

    entities: list[SensorEntity] = [
        ShareHouseSummarySensor(coordinator, description)
        for description in HOUSEHOLD_SENSOR_DESCRIPTIONS
    ]

    known_resident_ids: set[str] = set()
    for resident in _ledger_residents(coordinator.data):
        resident_id = str(resident["resident_id"])
        known_resident_ids.add(resident_id)
        entities.append(ShareHouseResidentBalanceSensor(coordinator, resident_id))

    async_add_entities(entities)

    @callback
    def _async_add_new_resident_sensors() -> None:
        new_entities: list[SensorEntity] = []
        for resident in _ledger_residents(coordinator.data):
            resident_id = str(resident["resident_id"])
            if resident_id not in known_resident_ids:
                known_resident_ids.add(resident_id)
                new_entities.append(ShareHouseResidentBalanceSensor(coordinator, resident_id))
        if new_entities:
            async_add_entities(new_entities)

    entry.async_on_unload(coordinator.async_add_listener(_async_add_new_resident_sensors))


def _ledger_residents(data: ShareHouseCoordinatorData | None) -> list[dict[str, Any]]:
    if data is None:
        return []
    raw = data.ledger_balances.get("residents")
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict) and item.get("resident_id")]


class ShareHouseSummarySensor(
    CoordinatorEntity[ShareHouseDataUpdateCoordinator],
    SensorEntity,
):
    """Household-level summary sensor attached to the parent ShareHouse hub device."""

    entity_description: ShareHouseSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ShareHouseDataUpdateCoordinator,
        description: ShareHouseSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.repo_slug_id}_{description.key}"
        self._attr_device_info = coordinator.hub_device_info

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Return the household currency for monetary summary sensors."""
        if self.entity_description.is_monetary:
            return self.coordinator.currency
        return self.entity_description.native_unit_of_measurement

    @property
    def native_value(self) -> Any:
        """Return the sensor value from the latest coordinator snapshot."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return exact integer cent values and contextual metadata."""
        if self.coordinator.data is None or self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.coordinator.data)


class ShareHouseResidentBalanceSensor(
    CoordinatorEntity[ShareHouseDataUpdateCoordinator],
    SensorEntity,
):
    """Per-resident operational net balance sensor keyed on immutable resident_id."""

    _attr_has_entity_name = True
    _attr_translation_key = "resident_net_balance"
    _attr_name = "Net Balance"
    _attr_icon = "mdi:account-cash"
    _attr_device_class = SensorDeviceClass.MONETARY

    def __init__(
        self,
        coordinator: ShareHouseDataUpdateCoordinator,
        resident_id: str,
    ) -> None:
        super().__init__(coordinator)
        self._resident_id = resident_id
        self._attr_unique_id = f"{coordinator.repo_slug_id}_resident_{resident_id}_net_balance"
        record = self._resident_record()
        display_name = str(record.get("display_name")) if record else resident_id
        self._attr_device_info = coordinator.resident_device_info(resident_id, display_name)

    def _resident_record(self) -> dict[str, Any] | None:
        for resident in _ledger_residents(self.coordinator.data):
            if str(resident["resident_id"]) == self._resident_id:
                return resident
        return None

    @property
    def available(self) -> bool:
        """Return True while the coordinator is healthy and the resident is present."""
        return bool(super().available and self._resident_record() is not None)

    @property
    def native_unit_of_measurement(self) -> str:
        """Return the household currency code."""
        return self.coordinator.currency

    @property
    def native_value(self) -> Decimal | None:
        """Return the resident's net operational balance (positive = owes house)."""
        record = self._resident_record()
        if record is None:
            return None
        return _cents_to_decimal(int(record.get("operational_receivable_cents") or 0))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose exact integer minor units and ring-fenced deposit balances."""
        record = self._resident_record()
        if record is None:
            return None
        return {
            "resident_id": self._resident_id,
            "display_name": str(record.get("display_name") or ""),
            "operational_receivable_cents": int(record.get("operational_receivable_cents") or 0),
            "bond_held_cents": int(record.get("bond_held_cents") or 0),
            "prepaid_rent_cents": int(record.get("prepaid_rent_cents") or 0),
            "holdback_cents": int(record.get("holdback_cents") or 0),
            "cent_debt_micro_units": int(record.get("cent_debt_micro_units") or 0),
            "currency": self.coordinator.currency,
        }
