"""RFC 8601 / RFC 7489 bank-alert anti-spoofing gate & Contract #3 BankTransactionEvent builder."""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime
from typing import Literal

from sharehouse.schemas.banking import (
    BankDirection,
    BankTransactionEvent,
    EmailAuthTelemetry,
    PaymentRail,
)

OFFICIAL_BANK_DOMAINS: dict[str, str] = {
    "westpac.com.au": "westpac",
    "nab.com.au": "nab",
    "stgeorge.com.au": "stgeorge",
}

_AUTHSERV_RE = re.compile(r"^\s*([A-Za-z0-9._-]+)")
_KV_RESULT_RE = re.compile(
    r"\b(spf|dkim|dmarc)\s*=\s*(pass|fail|softfail|neutral|none|temperror|permerror|bestguesspass)\b",
    re.IGNORECASE,
)
_HEADER_D_RE = re.compile(r"\bheader\.d\s*=\s*([A-Za-z0-9._-]+)", re.IGNORECASE)
_HEADER_FROM_RE = re.compile(r"\bheader\.from\s*=\s*([A-Za-z0-9._-]+)", re.IGNORECASE)

_PAYID_SCAM_RE = re.compile(r"(?i)\bpayid\b")
_AMOUNT_RE = re.compile(r"(?i)(?:AU)?\$\s*([0-9]{1,3}(?:,[0-9]{3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})")
_CREDIT_CUE_RE = re.compile(
    r"(?i)\b(?:received|credited|deposit(?:ed)?|incoming|transfer\s+to\s+your)\b"
)
_DEBIT_CUE_RE = re.compile(
    r"(?i)\b(?:paid|debited|withdrawn|purchase|payment\s+to|sent|bpay\s+payment)\b"
)
_OSKO_TAG_RE = re.compile(r"\b(SH-\d{4}-\d{2}-[A-Z0-9_-]+)\b", re.IGNORECASE)
_BPAY_BILLER_RE = re.compile(r"(?i)\bbiller\s*code[:\s]+(\d{3,10})\b")
_BPAY_CRN_RE = re.compile(r"(?i)\b(?:crn|ref(?:erence)?)[:\s]+(\d{2,20})\b")


@dataclass(frozen=True)
class AntiSpoofResult:
    verified: bool
    bank_slug: str | None
    authserv_id: str | None
    spf: str | None
    dkim: str | None
    dmarc: str | None
    dkim_domain: str | None
    sender_domain: str | None
    failure_reason: str | None = None


def _domain_aligned(candidate: str | None, bank_domain: str) -> bool:
    if not candidate:
        return False
    c = candidate.strip().lower()
    b = bank_domain.strip().lower()
    return c == b or c.endswith(f".{b}")


def _extract_matching_bank_domain(
    sender_domain: str | None,
    allowed_domains: dict[str, str],
) -> tuple[str | None, str | None]:
    if not sender_domain:
        return None, None
    sd = sender_domain.lower()
    for allowed, slug in allowed_domains.items():
        if sd == allowed or sd.endswith(f".{allowed}"):
            return allowed, slug
    return None, None


def verify_bank_alert_authenticity(
    msg: Message,
    *,
    trusted_authserv_id: str | None,
    allowed_bank_domains: dict[str, str] | None = None,
) -> AntiSpoofResult:
    """Enforce single From:, PayID anti-scam reject, topmost trusted authserv-id, and aligned SPF/DKIM/DMARC."""
    bank_map = allowed_bank_domains or OFFICIAL_BANK_DOMAINS

    # 1. Single From: header enforcement (RFC 5322 §3.6.2)
    from_headers = msg.get_all("From", [])
    if len(from_headers) != 1:
        return AntiSpoofResult(
            verified=False,
            bank_slug=None,
            authserv_id=None,
            spf=None,
            dkim=None,
            dmarc=None,
            dkim_domain=None,
            sender_domain=None,
            failure_reason="multiple_or_missing_from_header",
        )

    parsed_addrs = getaddresses(from_headers)
    if len(parsed_addrs) != 1 or "@" not in parsed_addrs[0][1]:
        return AntiSpoofResult(
            verified=False,
            bank_slug=None,
            authserv_id=None,
            spf=None,
            dkim=None,
            dmarc=None,
            dkim_domain=None,
            sender_domain=None,
            failure_reason="invalid_single_from_address",
        )

    display_name, email_addr = parsed_addrs[0]
    email_addr = email_addr.strip().lower()
    sender_domain = email_addr.rsplit("@", 1)[1]

    # 2. PayID anti-scam hard reject (AusPayPlus: PayID never sends emails directly)
    if _PAYID_SCAM_RE.search(display_name) or "payid" in email_addr or "payid" in sender_domain:
        return AntiSpoofResult(
            verified=False,
            bank_slug=None,
            authserv_id=None,
            spf=None,
            dkim=None,
            dmarc=None,
            dkim_domain=None,
            sender_domain=sender_domain,
            failure_reason="payid_anti_scam_rejected",
        )

    matched_bank_domain, bank_slug = _extract_matching_bank_domain(sender_domain, bank_map)
    if matched_bank_domain is None:
        return AntiSpoofResult(
            verified=False,
            bank_slug=None,
            authserv_id=None,
            spf=None,
            dkim=None,
            dmarc=None,
            dkim_domain=None,
            sender_domain=sender_domain,
            failure_reason="sender_domain_not_in_bank_allowlist",
        )

    # 3. Direct delivery requirement (reject forwarded emails)
    subject = str(msg.get("Subject") or "")
    if re.match(r"^\s*(?:fw|fwd)\s*:", subject, re.IGNORECASE):
        return AntiSpoofResult(
            verified=False,
            bank_slug=bank_slug,
            authserv_id=None,
            spf=None,
            dkim=None,
            dmarc=None,
            dkim_domain=None,
            sender_domain=sender_domain,
            failure_reason="forwarded_bank_alert_rejected",
        )
    for fwd_hdr in ("Resent-From", "X-Forwarded-For", "X-Forwarded-To"):
        if msg.get(fwd_hdr):
            return AntiSpoofResult(
                verified=False,
                bank_slug=bank_slug,
                authserv_id=None,
                spf=None,
                dkim=None,
                dmarc=None,
                dkim_domain=None,
                sender_domain=sender_domain,
                failure_reason="forwarded_header_present",
            )

    # 4. Topmost trusted Authentication-Results header (RFC 8601 §5)
    if not trusted_authserv_id or not trusted_authserv_id.strip():
        return AntiSpoofResult(
            verified=False,
            bank_slug=bank_slug,
            authserv_id=None,
            spf=None,
            dkim=None,
            dmarc=None,
            dkim_domain=None,
            sender_domain=sender_domain,
            failure_reason="no_trusted_authserv_id_configured",
        )

    target_authserv = trusted_authserv_id.strip().lower()
    chosen_hdr: str | None = None
    chosen_authserv: str | None = None
    for raw_hdr in msg.get_all("Authentication-Results", []):
        m = _AUTHSERV_RE.match(raw_hdr)
        if not m:
            continue
        hdr_serv = m.group(1).strip().lower()
        if hdr_serv == target_authserv:
            chosen_hdr = raw_hdr
            chosen_authserv = hdr_serv
            break  # Topmost trusted header ONLY; ignore lower headers

    if chosen_hdr is None:
        return AntiSpoofResult(
            verified=False,
            bank_slug=bank_slug,
            authserv_id=None,
            spf=None,
            dkim=None,
            dmarc=None,
            dkim_domain=None,
            sender_domain=sender_domain,
            failure_reason="trusted_authserv_header_missing",
        )

    results: dict[str, str] = {}
    for proto, res in _KV_RESULT_RE.findall(chosen_hdr):
        p_low = proto.lower()
        if p_low not in results:
            results[p_low] = res.lower()

    spf = results.get("spf")
    dkim = results.get("dkim")
    dmarc = results.get("dmarc")

    dkim_d_match = _HEADER_D_RE.search(chosen_hdr)
    dkim_domain = dkim_d_match.group(1).lower() if dkim_d_match else None
    from_d_match = _HEADER_FROM_RE.search(chosen_hdr)
    dmarc_from_domain = from_d_match.group(1).lower() if from_d_match else None

    if spf != "pass" or dkim != "pass" or dmarc != "pass":
        return AntiSpoofResult(
            verified=False,
            bank_slug=bank_slug,
            authserv_id=chosen_authserv,
            spf=spf,
            dkim=dkim,
            dmarc=dmarc,
            dkim_domain=dkim_domain,
            sender_domain=sender_domain,
            failure_reason="spf_dkim_dmarc_not_all_pass",
        )

    if not _domain_aligned(dkim_domain, matched_bank_domain):
        return AntiSpoofResult(
            verified=False,
            bank_slug=bank_slug,
            authserv_id=chosen_authserv,
            spf=spf,
            dkim=dkim,
            dmarc=dmarc,
            dkim_domain=dkim_domain,
            sender_domain=sender_domain,
            failure_reason="dkim_domain_misaligned",
        )

    if dmarc_from_domain is not None and not _domain_aligned(
        dmarc_from_domain, matched_bank_domain
    ):
        return AntiSpoofResult(
            verified=False,
            bank_slug=bank_slug,
            authserv_id=chosen_authserv,
            spf=spf,
            dkim=dkim,
            dmarc=dmarc,
            dkim_domain=dkim_domain,
            sender_domain=sender_domain,
            failure_reason="dmarc_header_from_misaligned",
        )

    return AntiSpoofResult(
        verified=True,
        bank_slug=bank_slug,
        authserv_id=chosen_authserv,
        spf=spf,
        dkim=dkim,
        dmarc=dmarc,
        dkim_domain=dkim_domain,
        sender_domain=sender_domain,
    )


def _parse_amount_cents(text: str) -> int | None:
    m = _AMOUNT_RE.search(text)
    if not m:
        return None
    raw = m.group(1).replace(",", "")
    try:
        dec = Decimal(raw) * Decimal(100)
        cents = int(dec.to_integral_value())
        return cents if cents > 0 else None
    except (InvalidOperation, ValueError):
        return None


def _parse_occurred_at_utc(msg: Message) -> str:
    raw_date = msg.get("Date")
    if raw_date:
        try:
            dt = parsedate_to_datetime(raw_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError):
            pass
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_bank_alert_event(
    msg: Message,
    body_text: str,
    *,
    account_id: str,
    account_mode: Literal["MIXED_PERSONAL", "DEDICATED_HOUSE"] = "MIXED_PERSONAL",
    trusted_authserv_id: str | None = None,
    currency: str = "AUD",
    allowed_bank_domains: dict[str, str] | None = None,
) -> tuple[BankTransactionEvent | None, AntiSpoofResult]:
    """Verify authenticity and construct Contract #3 BankTransactionEvent (fail-closed)."""
    spoof_res = verify_bank_alert_authenticity(
        msg,
        trusted_authserv_id=trusted_authserv_id,
        allowed_bank_domains=allowed_bank_domains,
    )

    subject = str(msg.get("Subject") or "")
    combined = f"{subject}\n{body_text}".strip()
    amount_cents = _parse_amount_cents(combined)
    if amount_cents is None:
        return None, spoof_res

    direction: BankDirection = "credit"
    if _DEBIT_CUE_RE.search(combined) and not _CREDIT_CUE_RE.search(combined):
        direction = "debit"

    payment_rail: PaymentRail = "unknown"
    lowered = combined.lower()
    if "osko" in lowered:
        payment_rail = "npp_osko"
    elif "payid" in lowered:
        payment_rail = "payid"
    elif "bpay" in lowered:
        payment_rail = "bpay"
    elif "direct debit" in lowered:
        payment_rail = "becs_direct_debit"
    elif "payto" in lowered:
        payment_rail = "payto"

    osko_m = _OSKO_TAG_RE.search(combined)
    osko_ref = osko_m.group(1) if osko_m else None
    biller_m = _BPAY_BILLER_RE.search(combined)
    crn_m = _BPAY_CRN_RE.search(combined)
    bpay_biller_code = biller_m.group(1) if biller_m else None
    bpay_crn = crn_m.group(1) if (bpay_biller_code and crn_m) else None

    occurred_at = _parse_occurred_at_utc(msg)
    message_id = str(msg.get("Message-ID") or "").strip() or None
    dedup_seed = (
        f"email_alert|{account_id}|{message_id or combined[:128]}|{amount_cents}|{occurred_at}"
    )
    dedup_hash = hashlib.sha256(dedup_seed.encode("utf-8")).hexdigest()

    if spoof_res.verified:
        trust_level: Literal["verified_dkim_email", "unverified_quarantine"] = "verified_dkim_email"
        visibility_scope: Literal["PRIVATE_QUARANTINE", "SHARED_HOUSE"] = (
            "SHARED_HOUSE" if account_mode == "DEDICATED_HOUSE" else "PRIVATE_QUARANTINE"
        )
        email_auth: EmailAuthTelemetry | None = EmailAuthTelemetry(
            sender_domain=spoof_res.sender_domain or "unknown.invalid",
            spf="pass",
            dkim="pass",
            dmarc="pass",
            dkim_domain=spoof_res.dkim_domain,
            message_id=message_id,
        )
    else:
        trust_level = "unverified_quarantine"
        visibility_scope = "PRIVATE_QUARANTINE"
        email_auth = None

    event = BankTransactionEvent(
        schema_version="1.0.0",
        event_id=str(uuid.uuid4()),
        external_tx_id=message_id,
        dedup_hash=dedup_hash,
        source_adapter="email_alert",
        trust_level=trust_level,
        status="PENDING_TENTATIVE",
        account_id=account_id,
        direction=direction,
        amount_cents=amount_cents,
        currency=currency,
        occurred_at=occurred_at,
        settled_at=None,
        running_balance_cents=None,
        counterparty_name=None,
        description=subject[:1024] or "Bank transaction alert",
        payment_rail=payment_rail,
        bpay_biller_code=bpay_biller_code,
        bpay_crn=bpay_crn,
        osko_reference=osko_ref,
        visibility_scope=visibility_scope,
        raw_text=combined[:2048] if combined else None,
        email_auth=email_auth,
        source_metadata={
            "anti_spoof_verified": spoof_res.verified,
            "failure_reason": spoof_res.failure_reason,
            "authserv_id": spoof_res.authserv_id,
            "bank_slug": spoof_res.bank_slug,
        },
    )
    return event, spoof_res
