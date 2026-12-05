"""Android HA Companion allowlist & iOS 27 Shortcuts mobile push normalizer (tentative_push)."""

from __future__ import annotations

import re
import uuid
from decimal import Decimal
from typing import Any

from sharehouse.banking.base import AdapterCapability, AdapterTier, TransactionSource
from sharehouse.banking.dedup import compute_mobile_push_dedup_hash

ANDROID_BANKING_PACKAGE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "au.com.up.money",
        "com.commbank.netbank",
        "org.westpac.bank",
        "au.com.nab.mobile",
        "com.anz.android.gomoney",
        "com.macquarie.mobilebanking",
        "au.com.ingdirect.android",
    }
)

IOS_BANKING_BUNDLE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "au.com.up.money",
        "com.commbank.cba",
        "com.commbank.netbank",
        "au.com.westpac.Westpac",
        "au.com.nab.NABMobile",
        "com.anz.ANZ",
        "com.macquarie.banking",
        "au.com.ingdirect.ing",
    }
)

_AMOUNT_RE = re.compile(r"\$([0-9,]+(?:\.[0-9]{1,2})?)")
_TAG_RE = re.compile(r"\b(SH-20[0-9]{2}-(?:0[1-9]|1[0-2])-[A-Z]{2,8}(?:-[0-9]{1,6})?)\b")
_FROM_RE = re.compile(
    r"\bfrom\s+([A-Za-z][A-Za-z0-9\s'.-]{1,60}?)(?:\s+(?:for|ref|via|:|\$)|$)", re.IGNORECASE
)


class UnapprovedPushPackageError(ValueError):
    """Raised when mobile push package is not in the AU banking app allowlist."""


def normalize_mobile_push_payload(
    *,
    source_adapter: str,
    package: str,
    title: str,
    text: str,
    timestamp_utc: str,
    account_id: str,
    device_id: str | None = None,
) -> dict[str, Any]:
    """Normalize Android HA Companion or iOS 27 Shortcuts push into tentative_push BankTransactionEvent."""
    pkg = package.strip()
    if source_adapter == "android_notification":
        if pkg not in ANDROID_BANKING_PACKAGE_ALLOWLIST:
            raise UnapprovedPushPackageError(
                f"Android package {pkg!r} is not in the allowlisted Australian banking apps"
            )
    elif source_adapter == "ios_shortcut":
        if pkg not in IOS_BANKING_BUNDLE_ALLOWLIST and pkg not in ANDROID_BANKING_PACKAGE_ALLOWLIST:
            raise UnapprovedPushPackageError(
                f"iOS bundle {pkg!r} is not in the allowlisted Australian banking apps"
            )
    else:
        raise ValueError(f"Unsupported mobile push adapter: {source_adapter!r}")

    combined = f"{title} {text}".strip()
    lower = combined.casefold()
    amt_m = _AMOUNT_RE.search(combined)
    if not amt_m:
        raise ValueError("Mobile push notification does not contain a parseable dollar amount")

    d = Decimal(amt_m.group(1).replace(",", ""))
    amount_cents = int((d * 100).quantize(Decimal("1")))
    if amount_cents <= 0:
        raise ValueError("Mobile push transaction amount must be positive")

    if any(
        w in lower
        for w in ("received", "deposited", "paid you", "transfer from", "incoming", "credit")
    ):
        direction = "credit"
    else:
        direction = "debit"

    tag_m = _TAG_RE.search(combined.upper())
    osko_ref = tag_m.group(1) if tag_m else None

    cp_m = _FROM_RE.search(combined)
    counterparty = cp_m.group(1).strip() if cp_m else None

    rail = (
        "npp_osko"
        if ("osko" in lower or osko_ref)
        else ("payid" if "payid" in lower else "unknown")
    )
    dedup_hash = compute_mobile_push_dedup_hash(
        source_adapter,
        account_id,
        timestamp_utc,
        direction,
        amount_cents,
        combined,
    )
    meta: dict[str, Any] = {"android_package": pkg}
    if device_id:
        meta["device_id"] = device_id

    return {
        "schema_version": "1.0.0",
        "event_id": str(uuid.uuid4()),
        "external_tx_id": None,
        "dedup_hash": dedup_hash,
        "source_adapter": source_adapter,
        "trust_level": "tentative_push",
        "status": "PENDING_TENTATIVE",
        "account_id": account_id,
        "direction": direction,
        "amount_cents": amount_cents,
        "currency": "AUD",
        "occurred_at": timestamp_utc,
        "settled_at": None,
        "running_balance_cents": None,
        "counterparty_name": counterparty[:256] if counterparty else None,
        "description": combined[:1024],
        "payment_rail": rail,
        "bpay_biller_code": None,
        "bpay_crn": None,
        "osko_reference": osko_ref,
        "visibility_scope": "PRIVATE_QUARANTINE",
        "payid_hint": None,
        "raw_text": combined[:2048],
        "occurrence_index": 0,
        "email_auth": None,
        "upgraded_from_event_id": None,
        "source_metadata": meta,
    }


class MobilePushSource(TransactionSource):
    adapter_id = "android_notification"
    tier = AdapterTier.TIER_3_NON_API
    default_trust_level = "tentative_push"
    capabilities = frozenset({AdapterCapability.ZERO_COST})

    async def health_check(self) -> dict[str, str]:
        return {"status": "ok", "adapter": self.adapter_id}

    async def list_accounts(self) -> list[dict[str, Any]]:
        return []
