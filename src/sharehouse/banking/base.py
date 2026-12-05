"""Pluggable TransactionSource abstract contract, adapter tiers, and prohibition guards."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

APPROVED_SOURCE_ADAPTERS: frozenset[str] = frozenset(
    {
        "up_api",
        "banksync",
        "redbark",
        "pocketsmith",
        "simplefin",
        "ofx_import",
        "csv_import",
        "pdf_import",
        "email_alert",
        "android_notification",
        "ios_shortcut",
    }
)

# ASIC ePayments Code Clause 12.2 hard ban on screen-scraping & excluded non-AU/closed aggregators
FORBIDDEN_ADAPTERS: frozenset[str] = frozenset(
    {
        "plaid",
        "gocardless",
        "nordigen",
        "akahu",
        "buxfer",
        "frollo",
        "yodlee",
        "mx",
        "tiller",
        "lunch_money",
        "screen_scrape",
        "screen_scraper",
        "playwright_scraper",
        "selenium_scraper",
    }
)


class BankingAdapterError(Exception):
    """Base exception for ShareHouse banking adapter failures."""


class ScreenScrapingForbiddenError(BankingAdapterError):
    """Raised if any screen-scraping adapter or banking password/PIN is supplied."""


class WebhookSignatureError(BankingAdapterError):
    """Raised when webhook HMAC / Standard Webhooks verification fails."""


class WebhookQuotaExceededError(BankingAdapterError):
    """Raised when Up Bank's 10-webhook PAT limit would be exceeded."""


class AuthExpiredError(BankingAdapterError):
    """Raised when an adapter PAT or OAuth/CDR consent token is invalid or expired."""


class AdapterTier(StrEnum):
    TIER_1_DIRECT_API = "tier_1_direct_api"
    TIER_2_CDR_BRIDGE = "tier_2_cdr_bridge"
    TIER_3_NON_API = "tier_3_non_api"
    INTL_OPEN_BANKING = "intl_open_banking"


class AdapterCapability(StrEnum):
    REALTIME_WEBHOOKS = "realtime_webhooks"
    INCREMENTAL_POLL = "incremental_poll"
    HISTORICAL_BACKFILL = "historical_backfill"
    BATCH_FILE_IMPORT = "batch_file_import"
    CONSENT_EXPIRY_TRACKING = "consent_expiry_tracking"
    PENDING_HELD_LIFECYCLE = "pending_held_lifecycle"
    RUNNING_BALANCE_PROVIDED = "running_balance_provided"
    FULL_280_CHAR_NPP_MEMO = "full_280_char_npp_memo"
    BPAY_FIELDS_STRUCTURED = "bpay_fields_structured"
    ZERO_COST = "zero_cost"


@dataclass(frozen=True)
class SyncCursor:
    opaque_token: str | None = None
    last_occurred_at: datetime | None = None
    high_watermark_id: str | None = None


@dataclass(frozen=True)
class ConsentStatus:
    connection_id: str
    institution_name: str
    consent_expires_at: datetime | None
    days_remaining: int | None
    requires_reauth: bool
    reauth_url: str | None = None


def assert_adapter_allowed(source_adapter: str) -> None:
    """Reject any screen-scraping or excluded adapter per ASIC ePayments Code Clause 12.2."""
    normalized = source_adapter.strip().lower()
    if normalized in FORBIDDEN_ADAPTERS or "scrape" in normalized:
        raise ScreenScrapingForbiddenError(
            f"Adapter '{source_adapter}' is strictly prohibited under ASIC ePayments Code Clause 12.2"
        )
    if normalized not in APPROVED_SOURCE_ADAPTERS:
        raise ScreenScrapingForbiddenError(
            f"Adapter '{source_adapter}' is not in the approved Australian banking adapter allowlist"
        )


class TransactionSource(ABC):
    """Unified provider-agnostic banking ingestion contract."""

    adapter_id: str
    tier: AdapterTier
    default_trust_level: str
    capabilities: frozenset[AdapterCapability]

    @abstractmethod
    async def health_check(self) -> dict[str, str]:
        """Verify upstream auth/connectivity without mutating state."""

    @abstractmethod
    async def list_accounts(self) -> list[dict[str, Any]]:
        """Return discoverable external accounts (id, display_name, account_type, ownership_type)."""

    async def fetch_transactions(
        self,
        account_id: str,
        cursor: SyncCursor | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], SyncCursor]:
        """Incremental pull normalized to BankTransactionEvent dicts."""
        raise NotImplementedError(f"{self.adapter_id} does not support polling")

    async def parse_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> list[dict[str, Any]]:
        """Verify HMAC / Standard Webhooks signature BEFORE JSON parsing."""
        raise NotImplementedError(f"{self.adapter_id} does not support webhooks")

    async def parse_file(
        self,
        account_id: str,
        filename: str,
        content: bytes,
        preset: str | None = None,
    ) -> list[dict[str, Any]]:
        """Parse OFX/QFX/CSV/PDF file into deduplicated BankTransactionEvent dicts."""
        raise NotImplementedError(f"{self.adapter_id} does not support file import")

    async def check_consent_status(self) -> ConsentStatus | None:
        """Return CDR Rule 4.14 (12-month) consent lifecycle metadata if applicable."""
        return None
