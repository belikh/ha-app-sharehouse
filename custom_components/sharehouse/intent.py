"""Assist voice intent handlers forwarding caller ha_user_id to :8097."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent

from .api import ShareHouseApiError, ShareHouseForbiddenError
from .const import (
    DOMAIN,
    INTENT_ADD_SUPPLY,
    INTENT_COMPLETE_CHORE,
    INTENT_NEXT_BILL_DUE,
    INTENT_WHO_OWES_MONEY,
)

_INTENTS_REGISTERED_KEY = "_intents_registered"
_MUTATING_INTENTS: frozenset[str] = frozenset({"complete_chore", "add_supply"})


def _get_active_runtime(hass: HomeAssistant) -> Any | None:
    """Return the first active ShareHouseRuntimeData registered in hass.data."""
    domain_data = hass.data.get(DOMAIN)
    if not isinstance(domain_data, dict):
        return None
    for key, value in domain_data.items():
        if str(key).startswith("_"):
            continue
        if hasattr(value, "client") and hasattr(value, "coordinator"):
            return value
    return None


class _BaseShareHouseIntentHandler(intent.IntentHandler):
    """Base Assist handler enforcing caller ha_user_id forwarding to /assist-query."""

    api_intent: str

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        """Forward the intent and caller's ha_user_id to ShareHouse :8097."""
        context = getattr(intent_obj, "context", None)
        ha_user_id = str(getattr(context, "user_id", None) or "").strip()
        if not ha_user_id:
            raise intent.IntentHandleError(
                "A signed-in Home Assistant user is required for ShareHouse voice commands.",
                "missing_user_id",
            )

        runtime = _get_active_runtime(intent_obj.hass)
        if runtime is None:
            raise intent.IntentHandleError(
                "ShareHouse integration is not currently configured.",
                "not_configured",
            )

        raw_slots = intent_obj.slots or {}
        validated_slots = (
            self.async_validate_slots(raw_slots)
            if getattr(self, "slot_schema", None)
            else raw_slots
        )
        api_slots: dict[str, Any] = {}
        for slot_name, slot_data in validated_slots.items():
            val = slot_data.get("value") if isinstance(slot_data, dict) else slot_data
            if val is not None and str(val).strip():
                api_slots[slot_name] = val

        try:
            result = await runtime.client.async_assist_query(
                intent=self.api_intent,
                ha_user_id=ha_user_id,
                slots=api_slots,
            )
        except ShareHouseForbiddenError as err:
            raise intent.IntentHandleError(
                err.message,
                err.error_code or "forbidden",
            ) from err
        except ShareHouseApiError as err:
            raise intent.IntentHandleError(
                err.message,
                err.error_code or "api_error",
            ) from err

        if self.api_intent in _MUTATING_INTENTS and result.get("handled"):
            await runtime.coordinator.async_request_refresh()

        response = intent_obj.create_response()
        response.async_set_speech(str(result.get("speech") or ""))
        return response


class ShareHouseWhoOwesMoneyIntent(_BaseShareHouseIntentHandler):
    """Handle 'Who owes money?' queries via /api/v1/integration/assist-query."""

    intent_type = INTENT_WHO_OWES_MONEY
    description = "Report current ShareHouse resident balances."
    api_intent = "who_owes_money"


class ShareHouseNextBillDueIntent(_BaseShareHouseIntentHandler):
    """Handle 'When is the next bill due?' queries via /api/v1/integration/assist-query."""

    intent_type = INTENT_NEXT_BILL_DUE
    description = "Report the next upcoming approved ShareHouse utility bill."
    api_intent = "next_bill_due"


class ShareHouseCompleteChoreIntent(_BaseShareHouseIntentHandler):
    """Handle chore completion voice commands via /api/v1/integration/assist-query."""

    intent_type = INTENT_COMPLETE_CHORE
    description = "Mark an open ShareHouse chore as completed for the calling resident."
    api_intent = "complete_chore"
    slot_schema = {
        vol.Optional("chore_name"): intent.non_empty_string,
    }


class ShareHouseAddSupplyIntent(_BaseShareHouseIntentHandler):
    """Handle adding an item to the shared supplies list via /api/v1/integration/assist-query."""

    intent_type = INTENT_ADD_SUPPLY
    description = "Add an item to the ShareHouse shared supplies list."
    api_intent = "add_supply"
    slot_schema = {
        vol.Required("item"): intent.non_empty_string,
    }


INTENT_HANDLER_CLASSES: tuple[type[_BaseShareHouseIntentHandler], ...] = (
    ShareHouseWhoOwesMoneyIntent,
    ShareHouseNextBillDueIntent,
    ShareHouseCompleteChoreIntent,
    ShareHouseAddSupplyIntent,
)


async def async_setup_intents(hass: HomeAssistant) -> None:
    """Register all ShareHouse Assist intent handlers idempotently."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(_INTENTS_REGISTERED_KEY):
        return
    for handler_cls in INTENT_HANDLER_CLASSES:
        intent.async_register(hass, handler_cls())
    domain_data[_INTENTS_REGISTERED_KEY] = True
