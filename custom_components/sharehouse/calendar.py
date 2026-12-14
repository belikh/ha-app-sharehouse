"""Calendar platform exposing the ShareHouse house calendar."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ShareHouseDataUpdateCoordinator


def _parse_utc_datetime(raw: str) -> datetime:
    cleaned = raw.strip()
    if len(cleaned) == 10:
        parsed_date = date.fromisoformat(cleaned)
        return datetime.combine(parsed_date, time.min, tzinfo=UTC)
    parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _to_calendar_event(raw: dict[str, Any]) -> CalendarEvent:
    """Convert a ShareHouse /api/v1/calendar/events dict into a HA CalendarEvent."""
    all_day = bool(raw.get("all_day", False))
    starts_raw = str(raw["starts_at"])
    ends_raw = str(raw["ends_at"])

    start_val: date | datetime
    end_val: date | datetime
    if all_day:
        start_d = _parse_utc_datetime(starts_raw).date()
        end_d = _parse_utc_datetime(ends_raw).date()
        if end_d <= start_d:
            end_d = start_d + timedelta(days=1)
        start_val = start_d
        end_val = end_d
    else:
        start_dt = _parse_utc_datetime(starts_raw)
        end_dt = _parse_utc_datetime(ends_raw)
        if end_dt <= start_dt:
            end_dt = start_dt + timedelta(minutes=30)
        start_val = start_dt
        end_val = end_dt

    return CalendarEvent(
        summary=str(raw.get("title") or ""),
        start=start_val,
        end=end_val,
        description=raw.get("description"),
        uid=str(raw["id"]) if raw.get("id") is not None else None,
        rrule=raw.get("recurrence_rrule"),
    )


def _event_bounds_utc(event: CalendarEvent) -> tuple[datetime, datetime]:
    """Return comparable UTC (start, end) datetimes for timed or all-day events."""
    start_dt = (
        event.start.astimezone(UTC)
        if isinstance(event.start, datetime)
        else datetime.combine(event.start, time.min, tzinfo=UTC)
    )
    end_dt = (
        event.end.astimezone(UTC)
        if isinstance(event.end, datetime)
        else datetime.combine(event.end, time.min, tzinfo=UTC)
    )
    return start_dt, end_dt


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the ShareHouse house calendar entity."""
    runtime = getattr(entry, "runtime_data", None) or hass.data[DOMAIN][entry.entry_id]
    coordinator: ShareHouseDataUpdateCoordinator = runtime.coordinator
    async_add_entities([ShareHouseCalendarEntity(coordinator)])


class ShareHouseCalendarEntity(
    CoordinatorEntity[ShareHouseDataUpdateCoordinator],
    CalendarEntity,
):
    """Native Home Assistant CalendarEntity backed by ShareHouse /api/v1/calendar/events."""

    _attr_has_entity_name = True
    _attr_translation_key = "house_calendar"
    _attr_name = "House Calendar"
    _attr_icon = "mdi:calendar-home"

    def __init__(self, coordinator: ShareHouseDataUpdateCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.repo_slug_id}_house_calendar"
        self._attr_device_info = coordinator.hub_device_info

    @property
    def event(self) -> CalendarEvent | None:
        """Return the active or next upcoming ShareHouse calendar event."""
        if self.coordinator.data is None:
            return None
        now = datetime.now(UTC)
        candidates: list[tuple[datetime, CalendarEvent]] = []
        for raw in self.coordinator.data.calendar_events:
            if not raw.get("starts_at") or not raw.get("ends_at"):
                continue
            cal_event = _to_calendar_event(raw)
            start_dt, end_dt = _event_bounds_utc(cal_event)
            if end_dt > now:
                candidates.append((start_dt, cal_event))
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0])
        return candidates[0][1]

    async def async_get_events(
        self,
        hass: HomeAssistant,
        start_date: datetime,
        end_date: datetime,
    ) -> list[CalendarEvent]:
        """Fetch house calendar events overlapping [start_date, end_date] from :8097."""
        start_utc = (
            start_date.astimezone(UTC)
            if start_date.tzinfo is not None
            else start_date.replace(tzinfo=UTC)
        )
        end_utc = (
            end_date.astimezone(UTC)
            if end_date.tzinfo is not None
            else end_date.replace(tzinfo=UTC)
        )
        raw_events = await self.coordinator.client.async_get_calendar_events(
            start=start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            end=end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        events = [
            _to_calendar_event(raw)
            for raw in raw_events
            if raw.get("starts_at") and raw.get("ends_at")
        ]
        events.sort(key=lambda ev: _event_bounds_utc(ev)[0])
        return events
