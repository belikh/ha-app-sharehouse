"""Stage 1 email triage, plus-address hints, MIME magic bytes, and Layers 1-3A dedup."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field
from email.message import Message
from email.utils import getaddresses, parseaddr
from typing import Literal

TriageClass = Literal[
    "UTILITY_BILL",
    "BANK_TRANSACTION_ALERT",
    "IGNORE_NON_BILL",
    "DUPLICATE_SKIP",
    "QUARANTINE_UNKNOWN_SENDER",
]

_PLUS_CATEGORY_MAP: dict[str, str] = {
    "elec": "electricity",
    "electricity": "electricity",
    "power": "electricity",
    "gas": "gas",
    "water": "water",
    "net": "internet",
    "internet": "internet",
    "nbn": "internet",
    "rent": "rent",
    "rates": "council_rates",
    "council": "council_rates",
    "insurance": "insurance",
    "stream": "streaming",
    "streaming": "streaming",
    "bank": "bank_alert",
    "alerts": "bank_alert",
    "bankalerts": "bank_alert",
}

_BANK_ALERT_DOMAINS: frozenset[str] = frozenset(
    {
        "westpac.com.au",
        "nab.com.au",
        "stgeorge.com.au",
    }
)

_PROMO_SUBJECT_RE = re.compile(
    r"(?i)\b(?:newsletter|special[ \t]+offer|plan[ \t]+offer|refer[ \t]+a[ \t]+friend|"
    r"survey|unsubscribe|flash[ \t]+sale|promo(?:tion)?|marketing)\b"
)
_BILL_SUBJECT_RE = re.compile(
    r"(?i)\b(?:tax[ \t]+invoice|invoice|statement|your[ \t]+bill|electricity[ \t]+bill|"
    r"gas[ \t]+bill|water[ \t]+bill|internet[ \t]+bill|account[ \t]+statement|"
    r"payment[ \t]+due|amended[ \t]+tax[ \t]+invoice)\b"
)
_BANK_SUBJECT_RE = re.compile(
    r"(?i)\b(?:transaction[ \t]+alert|payment[ \t]+received|osko|payid|direct[ \t]+credit|"
    r"account[ \t]+alert|funds[ \t]+received|deposit[ \t]+alert)\b"
)


def compute_bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_message_dedup_key(
    mailbox: str,
    message_id: str | None,
    *,
    internaldate: str = "",
    from_hdr: str = "",
    subject: str = "",
    rfc822_size: int = 0,
) -> str:
    """Layer 2 dedup: SHA-256 of normalized Message-ID, or deterministic header fallback."""
    if message_id and message_id.strip():
        norm_mid = message_id.strip().lower()
        return hashlib.sha256(norm_mid.encode("utf-8")).hexdigest()
    norm_from = " ".join(from_hdr.split()).lower()
    norm_subj = " ".join(subject.split()).lower()
    fallback = f"{mailbox}|{internaldate.strip()}|{norm_from}|{norm_subj}|{rfc822_size}"
    return hashlib.sha256(fallback.encode("utf-8")).hexdigest()


def detect_magic_mime(raw_bytes: bytes) -> str | None:
    """Inspect leading magic bytes rather than trusting MIME headers or extensions."""
    if raw_bytes.startswith(b"%PDF-"):
        return "application/pdf"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


def is_allowed_attachment_mime(mime_type: str | None) -> bool:
    return mime_type in {
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/webp",
    }


def extract_domain(address: str | None) -> str | None:
    if not address:
        return None
    _, addr = parseaddr(address)
    if "@" not in addr:
        return None
    return addr.rsplit("@", 1)[1].strip().lower() or None


def extract_email_address(address: str | None) -> str | None:
    if not address:
        return None
    _, addr = parseaddr(address)
    addr = addr.strip().lower()
    return addr if "@" in addr else None


def extract_plus_category_hint(msg: Message) -> str | None:
    """Extract plus-addressing category hints (e.g. bills+elec@gmail.com -> electricity)."""
    candidates: list[str] = []
    for hdr in ("Delivered-To", "X-Original-To", "To"):
        candidates.extend(msg.get_all(hdr, []))
    for _, addr in getaddresses(candidates):
        if "@" not in addr:
            continue
        local = addr.split("@", 1)[0]
        if "+" not in local:
            continue
        tag = local.split("+", 1)[1].strip().lower()
        if tag in _PLUS_CATEGORY_MAP:
            return _PLUS_CATEGORY_MAP[tag]
    return None


def _domain_matches_allowlist(domain: str | None, allowlist: set[str] | frozenset[str]) -> bool:
    if not domain:
        return False
    d = domain.lower()
    return any(d == allowed or d.endswith(f".{allowed}") for allowed in allowlist)


def load_known_sender_allowlists(
    conn: sqlite3.Connection,
) -> tuple[set[str], set[str]]:
    """Return (vendor_sender_domains, whitelisted_resident_emails) from DB."""
    vendor_domains: set[str] = set()
    rows = conn.execute(
        "SELECT sender_domains_json, dkim_domains_json FROM vendor_profiles WHERE is_active = 1;"
    ).fetchall()
    for row in rows:
        for col in ("sender_domains_json", "dkim_domains_json"):
            try:
                items = json.loads(row[col] or "[]")
            except ValueError:
                items = []
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, str) and item.strip():
                        vendor_domains.add(item.strip().lower())

    resident_emails: set[str] = set()
    res_rows = conn.execute(
        "SELECT email FROM residents WHERE is_active = 1 AND email IS NOT NULL;"
    ).fetchall()
    for row in res_rows:
        em = str(row["email"]).strip().lower()
        if em:
            resident_emails.add(em)

    return vendor_domains, resident_emails


@dataclass(frozen=True)
class TriageDecision:
    triage_class: TriageClass
    from_address: str | None
    from_domain: str | None
    plus_category_hint: str | None
    forwarded_by_email: str | None = None
    matched_rule: str = ""
    has_list_unsubscribe: bool = False
    whitelist_overrode_unsubscribe: bool = False
    reasons: list[str] = field(default_factory=list)


def classify_email_message(
    msg: Message,
    *,
    vendor_domains: set[str] | frozenset[str],
    resident_emails: set[str] | frozenset[str],
    has_pdf_or_image_attachment: bool = False,
    bank_domains: set[str] | frozenset[str] = _BANK_ALERT_DOMAINS,
    already_seen_dedup: bool = False,
    attachment_already_seen: bool = False,
) -> TriageDecision:
    """Classify an inbound RFC 5322 email into one of the 5 canonical triage classes."""
    from_headers = msg.get_all("From", [])
    from_addrs = getaddresses(from_headers)
    first_addr = from_addrs[0][1].strip().lower() if from_addrs and from_addrs[0][1] else None
    from_domain = extract_domain(first_addr)
    subject = str(msg.get("Subject") or "")
    plus_hint = extract_plus_category_hint(msg)

    if already_seen_dedup or attachment_already_seen:
        return TriageDecision(
            triage_class="DUPLICATE_SKIP",
            from_address=first_addr,
            from_domain=from_domain,
            plus_category_hint=plus_hint,
            matched_rule="layer_2_or_3a_dedup",
        )

    is_vendor_sender = _domain_matches_allowlist(from_domain, vendor_domains)
    is_resident_forwarder = first_addr is not None and first_addr in {
        e.lower() for e in resident_emails
    }
    is_bank_sender = _domain_matches_allowlist(from_domain, bank_domains)
    is_whitelisted = is_vendor_sender or is_resident_forwarder or is_bank_sender

    # PayID scam / bank alert routing takes precedence when sender/subject signals bank alert
    if is_bank_sender or (
        first_addr is not None and "payid" in first_addr and _BANK_SUBJECT_RE.search(subject)
    ):
        return TriageDecision(
            triage_class="BANK_TRANSACTION_ALERT",
            from_address=first_addr,
            from_domain=from_domain,
            plus_category_hint=plus_hint,
            matched_rule="bank_alert_domain" if is_bank_sender else "payid_alert_heuristic",
        )

    if plus_hint == "bank_alert" and _BANK_SUBJECT_RE.search(subject):
        return TriageDecision(
            triage_class="BANK_TRANSACTION_ALERT",
            from_address=first_addr,
            from_domain=from_domain,
            plus_category_hint=plus_hint,
            matched_rule="plus_address_bank_alert",
        )

    has_unsubscribe = bool(msg.get("List-Unsubscribe") or msg.get("List-Unsubscribe-Post"))
    precedence = str(msg.get("Precedence") or "").strip().lower()
    is_bulk = precedence in {"bulk", "list", "junk"}
    is_promo_subject = bool(_PROMO_SUBJECT_RE.search(subject))

    # Promotional subject rejects even from vendors (e.g., "Origin Energy Special Plan Offer")
    if is_promo_subject and not _BILL_SUBJECT_RE.search(subject):
        return TriageDecision(
            triage_class="IGNORE_NON_BILL",
            from_address=first_addr,
            from_domain=from_domain,
            plus_category_hint=plus_hint,
            has_list_unsubscribe=has_unsubscribe,
            matched_rule="promo_subject_excluded",
        )

    # List-Unsubscribe / bulk marketing check with Vendor & Resident Whitelist Override
    if (has_unsubscribe or is_bulk) and not is_whitelisted:
        return TriageDecision(
            triage_class="IGNORE_NON_BILL",
            from_address=first_addr,
            from_domain=from_domain,
            plus_category_hint=plus_hint,
            has_list_unsubscribe=has_unsubscribe,
            matched_rule="list_unsubscribe_non_whitelisted",
        )

    whitelist_overrode = (has_unsubscribe or is_bulk) and is_whitelisted

    if is_vendor_sender:
        return TriageDecision(
            triage_class="UTILITY_BILL",
            from_address=first_addr,
            from_domain=from_domain,
            plus_category_hint=plus_hint,
            matched_rule="vendor_domain_match",
            has_list_unsubscribe=has_unsubscribe,
            whitelist_overrode_unsubscribe=whitelist_overrode,
        )

    if is_resident_forwarder:
        return TriageDecision(
            triage_class="UTILITY_BILL",
            from_address=first_addr,
            from_domain=from_domain,
            plus_category_hint=plus_hint,
            forwarded_by_email=first_addr,
            matched_rule="whitelisted_resident_forwarder",
            has_list_unsubscribe=has_unsubscribe,
            whitelist_overrode_unsubscribe=whitelist_overrode,
        )

    if (
        plus_hint
        and plus_hint != "bank_alert"
        and (has_pdf_or_image_attachment or _BILL_SUBJECT_RE.search(subject))
    ):
        return TriageDecision(
            triage_class="UTILITY_BILL",
            from_address=first_addr,
            from_domain=from_domain,
            plus_category_hint=plus_hint,
            matched_rule="plus_address_bill_hint",
            has_list_unsubscribe=has_unsubscribe,
        )

    if has_pdf_or_image_attachment and _BILL_SUBJECT_RE.search(subject):
        return TriageDecision(
            triage_class="QUARANTINE_UNKNOWN_SENDER",
            from_address=first_addr,
            from_domain=from_domain,
            plus_category_hint=plus_hint,
            matched_rule="unknown_sender_with_bill_attachment",
        )

    if not has_pdf_or_image_attachment and not _BILL_SUBJECT_RE.search(subject):
        return TriageDecision(
            triage_class="IGNORE_NON_BILL",
            from_address=first_addr,
            from_domain=from_domain,
            plus_category_hint=plus_hint,
            has_list_unsubscribe=has_unsubscribe,
            matched_rule="unrelated_no_bill_signals",
        )

    return TriageDecision(
        triage_class="QUARANTINE_UNKNOWN_SENDER",
        from_address=first_addr,
        from_domain=from_domain,
        plus_category_hint=plus_hint,
        matched_rule="unknown_sender_default",
    )
