"""To-do list platform exposing the ShareHouse shared supplies list."""

from __future__ import annotations

import uuid
from typing import Any

from homeassistant.components.todo import (
    TodoItem,
    TodoItemStatus,
    TodoListEntity,
    TodoListEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import ShareHouseApiError
from .const import DOMAIN
from .coordinator import ShareHouseDataUpdateCoordinator


def _format_consumable_description(item: dict[str, Any]) -> str | None:
    """Build a concise description from brand note, quantity, and preferred store."""
    parts: list[str] = []
    if item.get("brand_note"):
        parts.append(str(item["brand_note"]))
    if item.get("quantity") is not None:
        unit = str(item.get("unit") or "").strip()
        qty_str = f"{item['quantity']} {unit}".strip()
        parts.append(f"Qty: {qty_str}")
    if item.get("preferred_store"):
        parts.append(f"Store: {item['preferred_store']}")
    return " · ".join(parts) if parts else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the ShareHouse shared supplies to-do list entity."""
    runtime = getattr(entry, "runtime_data", None) or hass.data[DOMAIN][entry.entry_id]
    coordinator: ShareHouseDataUpdateCoordinator = runtime.coordinator
    async_add_entities([ShareHouseSuppliesTodoEntity(coordinator)])


class ShareHouseSuppliesTodoEntity(
    CoordinatorEntity[ShareHouseDataUpdateCoordinator],
    TodoListEntity,
):
    """Shared supplies list entity (todo.sharehouse_supplies) backed by :8097 /consumables."""

    _attr_has_entity_name = True
    _attr_translation_key = "supplies"
    _attr_name = "Supplies"
    _attr_icon = "mdi:cart-outline"
    _attr_supported_features = (
        TodoListEntityFeature.CREATE_TODO_ITEM | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
    )

    def __init__(self, coordinator: ShareHouseDataUpdateCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.repo_slug_id}_supplies"
        self._attr_device_info = coordinator.hub_device_info

    @property
    def todo_items(self) -> list[TodoItem]:
        """Return shared household supplies mapped to Home Assistant TodoItem records."""
        if self.coordinator.data is None:
            return []
        items: list[TodoItem] = []
        for raw in self.coordinator.data.consumables:
            status = (
                TodoItemStatus.NEEDS_ACTION
                if str(raw.get("status") or "").upper() == "NEEDED"
                else TodoItemStatus.COMPLETED
            )
            items.append(
                TodoItem(
                    uid=str(raw["id"]),
                    summary=str(raw.get("name") or ""),
                    status=status,
                    description=_format_consumable_description(raw),
                )
            )
        return items

    async def async_create_todo_item(self, item: TodoItem) -> None:
        """Create a shared supply item in ShareHouse via POST /api/v1/consumables."""
        summary = (item.summary or "").strip()
        if not summary:
            raise HomeAssistantError("Supply item name must not be empty.")
        try:
            await self.coordinator.client.async_create_consumable(
                name=summary[:160],
                brand_note=item.description[:160] if item.description else None,
                sync_ha_todo=False,
                idempotency_key=str(uuid.uuid4()),
            )
        except ShareHouseApiError as err:
            raise HomeAssistantError(f"Failed to add supply item: {err.message}") from err
        await self.coordinator.async_request_refresh()
