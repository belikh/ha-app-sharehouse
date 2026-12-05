"""DKIM/SPF/DMARC-verified Australian bank alert email parser (Westpac, NAB, St.George)."""

from __future__ import annotations

import re
import uuid
from decimal import Decimal
from typing import Any

from sharehouse.banking.base import AdapterCapability, AdapterTier, TransactionSource
from sharehouse.banking.dedup import compute_alert_dedup_hash

ALLOWED_AU_BANK_ALERT_DOMAINS: frozenset[str] = frozenset(
    {
        "westpac.com.au",
        "nab.com.au",
        "stgeorge.com.au",
        "bankofmelbourne.com.au",
        "banksa.com.au",
    }
)

_AMOUNT_RE = re.compile(r"\$([0-9,]+\.[0-9]{2})")
_TAG_RE = re.compile(r"\b(SH-20[0-9]{2}-(?:0[1-9]|1[0-2])-[A-Z]{2,8}(?:-[0-9]{1,6})?)\b")
_BPAY_RE = re.compile(
    r"bpay\b.*?(?:biller(?:\s*code)?[:\s]*)?(\d{3,10})\b.*?(?:crn[:\s]*|ref[:\s]*)?(\d{2,20})?",
    re.IGNORECASE,
)
_FROM_CP_RE = re.compile(r"\bfrom\s+([A-Z][A-Z0-9\s'.-]{1,60}?)(?:\s*\(|\s+was|\s+has|\s+Ref:|$)")


def _amount_to_cents(raw: str) -> int:
    d = Decimal(raw.replace(",", ""))
    return int((d * 100).quantize(Decimal("1")))


def parse_bank_alert_email(
    *,
    account_id: str,
    sender_address: str,
    sender_display_name: str | None,
    subject: str,
    body_text: str,
    occurred_at_utc: str,
    spf_result: str,
    dkim_result: str,
    dmarc_result: str,
    dkim_domain: str | None,
    message_id: str,
    account_mode: str = "MIXED_PERSONAL",
    allowed_domains: frozenset[str] = ALLOWED_AU_BANK_ALERT_DOMAINS,
) -> dict[str, Any]:
    """Parse Westpac/NAB/St.George bank alert email with mandatory anti-spoof gate.

    Failing PayID anti-scam check, domain allowlist, or SPF+DKIM+DMARC alignment
    forces `trust_level='unverified_quarantine'` and `visibility_scope='PRIVATE_QUARANTINE'`.
    """
    sender_domain = (
        sender_address.rsplit("@", 1)[-1].strip().casefold()
        if "@" in sender_address
        else sender_address.strip().casefold()
    )
    disp_lower = (sender_display_name or "").casefold()
    combined_text = f"{subject}\n{body_text}".strip()
    combined_lower = combined_text.casefold()

    # 1. PayID direct-email hard reject (PayID never sends emails directly)
    is_payid_spoof = "payid" in disp_lower or (
        "payid" in sender_domain and sender_domain not in allowed_domains
    )
    domain_allowed = sender_domain in allowed_domains
    dkim_aligned = bool(
        dkim_domain
        and (
            dkim_domain.casefold() == sender_domain
            or dkim_domain.casefold().endswith(f".{sender_domain}")
        )
    )
    triple_auth_pass = (
        spf_result == "pass"
        and dkim_result == "pass"
        and dmarc_result == "pass"
        and (dkim_domain is None or dkim_aligned)
    )

    quarantine_reason: str | None = None
    if is_payid_spoof:
        quarantine_reason = "SPOOFED_PAYID_DIRECT_EMAIL_AND_FAILED_DMARC"
    elif not domain_allowed:
        quarantine_reason = "UNTRUSTED_BANK_SENDER_DOMAIN"
    elif not triple_auth_pass:
        quarantine_reason = "FAILED_SPF_DKIM_DMARC_ALIGNMENT"

    verified = quarantine_reason is None
    trust_level = "verified_dkim_email" if verified else "unverified_quarantine"

    # Fail-closed MIXED_PERSONAL quarantine even for verified_dkim_email
    visibility_scope = (
        "SHARED_HOUSE" if (verified and account_mode == "DEDICATED_HOUSE") else "PRIVATE_QUARANTINE"
    )

    amt_m = _AMOUNT_RE.search(combined_text)
    amount_cents = _amount_to_cents(amt_m.group(1)) if amt_m else 1

    if any(
        w in combined_lower for w in ("debit", "withdrawn", "paid", "purchase", "sent", "charged")
    ):
        direction = "debit"
    else:
        direction = "credit"

    tag_m = _TAG_RE.search(combined_text.upper())
    osko_ref = tag_m.group(1) if tag_m else None

    cp_m = _FROM_CP_RE.search(combined_text)
    counterparty = cp_m.group(1).strip() if cp_m else None

    rail = "unknown"
    bpay_biller: str | None = None
    bpay_crn: str | None = None
    if "bpay" in combined_lower:
        rail = "bpay"
        bm = _BPAY_RE.search(combined_text)
        if bm:
            bpay_biller = bm.group(1)
            bpay_crn = bm.group(2) if bm.group(2) else None
    elif "osko" in combined_lower or osko_ref:
        rail = "npp_osko"
    elif "payid" in combined_lower:
        rail = "payid"

    dedup_hash = compute_alert_dedup_hash(account_id, message_id)
    meta: dict[str, Any] = {}
    if quarantine_reason:
        meta["quarantine_reason"] = quarantine_reason

    return {
        "schema_version": "1.0.0",
        "event_id": str(uuid.uuid4()),
        "external_tx_id": None,
        "dedup_hash": dedup_hash,
        "source_adapter": "email_alert",
        "trust_level": trust_level,
        "status": "PENDING_TENTATIVE",
        "account_id": account_id,
        "direction": direction,
        "amount_cents": max(1, amount_cents),
        "currency": "AUD",
        "occurred_at": occurred_at_utc,
        "settled_at": None,
        "running_balance_cents": None,
        "counterparty_name": counterparty[:256] if counterparty else None,
        "description": (subject or combined_text)[:1024],
        "payment_rail": rail,
        "bpay_biller_code": bpay_biller,
        "bpay_crn": bpay_crn,
        "osko_reference": osko_ref,
        "visibility_scope": visibility_scope,
        "payid_hint": None,
        "raw_text": combined_text[:2048],
        "occurrence_index": 0,
        "email_auth": {
            "sender_domain": sender_domain or "unknown.invalid",
            "spf": spf_result,
            "dkim": dkim_result,
            "dmarc": dmarc_result,
            "dkim_domain": dkim_domain,
            "message_id": message_id,
        },
        "upgraded_from_event_id": None,
        "source_metadata": meta or None,
    }


class EmailAlertSource(TransactionSource):
    adapter_id = "email_alert"
    tier = AdapterTier.TIER_3_NON_API
    default_trust_level = "verified_dkim_email"
    capabilities = frozenset({AdapterCapability.ZERO_COST})

    async def health_check(self) -> dict[str, str]:
        return {"status": "ok", "adapter": self.adapter_id}

    async def list_accounts(self) -> list[dict[str, Any]]:
        return []
