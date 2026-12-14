"""Constants for the ShareHouse Home Assistant companion integration."""

from __future__ import annotations

DOMAIN = "sharehouse"

CONF_HOST = "host"
CONF_PORT = "port"
CONF_TOKEN = "token"

DEFAULT_HOST = "d49a5b82-sharehouse"
DEFAULT_PORT = 8097
DEFAULT_APP_SLUG = "sharehouse"
DEFAULT_REPO_SLUG_ID = "d49a5b82_sharehouse"
DEFAULT_SCAN_INTERVAL_SECONDS = 60
DEFAULT_REQUEST_TIMEOUT_SECONDS = 15.0

SERVICE_IMPORT_ENERGY_BACKFILL = "import_energy_backfill"
ATTR_SINCE_DATE = "since_date"
ATTR_CATEGORY = "category"
ATTR_ENTRY_ID = "entry_id"

BACKFILL_CATEGORIES: tuple[str, ...] = ("electricity", "gas", "water")

INTENT_WHO_OWES_MONEY = "ShareHouseWhoOwesMoney"
INTENT_NEXT_BILL_DUE = "ShareHouseNextBillDue"
INTENT_COMPLETE_CHORE = "ShareHouseCompleteChore"
INTENT_ADD_SUPPLY = "ShareHouseAddSupply"

INTENT_TO_API_NAME: dict[str, str] = {
    INTENT_WHO_OWES_MONEY: "who_owes_money",
    INTENT_NEXT_BILL_DUE: "next_bill_due",
    INTENT_COMPLETE_CHORE: "complete_chore",
    INTENT_ADD_SUPPLY: "add_supply",
}

# Listener C (:8097) unconditionally strips and forbids Ingress identity headers.
# The companion client enforces this boundary defensively on outbound requests.
FORBIDDEN_HEADER_PREFIXES: tuple[str, ...] = ("x-remote-user-",)
FORBIDDEN_EXACT_HEADERS: frozenset[str] = frozenset({"x-ingress-path"})
