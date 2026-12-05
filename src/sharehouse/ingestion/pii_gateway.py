"""Fail-closed Local Reversible PII Redaction Gateway (CSPRNG nonce + leak scanner)."""

from __future__ import annotations

import contextlib
import copy
import json
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from sharehouse.ingestion.qr_decoder import verify_iban_mod97
from sharehouse.security.audit import AuditLogger

COMMON_WORD_STOPWORDS: frozenset[str] = frozenset(
    {
        "jan",
        "january",
        "feb",
        "february",
        "mar",
        "march",
        "apr",
        "april",
        "may",
        "jun",
        "june",
        "jul",
        "july",
        "aug",
        "august",
        "sep",
        "sept",
        "september",
        "oct",
        "october",
        "nov",
        "november",
        "dec",
        "december",
        "power",
        "energy",
        "water",
        "gas",
        "bill",
        "rate",
        "rates",
        "peak",
        "credit",
        "charge",
        "charges",
        "usage",
        "supply",
        "due",
        "total",
        "gst",
        "tax",
        "account",
        "invoice",
        "plan",
        "home",
        "house",
        "green",
    }
)

_CONTEXT_NAME_PREFIX_PATTERN = (
    r"(?:Account\s+Holder|Dear|Customer\s+Name|Attention|Billed\s+To|Mr|Ms|Mrs|Mx|Dr)"
    r"(?:\s*[:,-]\s*|\s+)"
)

_AU_STREET_SUFFIX_GROUPS: tuple[tuple[str, ...], ...] = (
    ("street", "st"),
    ("road", "rd"),
    ("avenue", "ave", "av"),
    ("drive", "dr"),
    ("parade", "pde"),
    ("crescent", "cres", "cr"),
    ("court", "ct"),
    ("place", "pl"),
    ("lane", "ln"),
    ("terrace", "tce"),
    ("highway", "hwy"),
    ("boulevard", "blvd"),
)
_STREET_SUFFIX_LOOKUP: dict[str, tuple[str, ...]] = {
    alias: grp for grp in _AU_STREET_SUFFIX_GROUPS for alias in grp
}

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_AU_PHONE_RE = re.compile(
    r"(?<!\d)(?:"
    r"\+?61[\s.-]*(?:\(0\)[\s.-]*)?(?:4\d{2}|[2378])[\s.-]*\d{3}[\s.-]*\d{3,4}"
    r"|04\d{2}[\s.-]*\d{3}[\s.-]*\d{3}"
    r"|\(?0[2378]\)?[\s.-]*\d{4}[\s.-]*\d{4}"
    r")(?!\d)"
)
_IBAN_CANDIDATE_RE = re.compile(r"\b([A-Za-z]{2}\d{2}(?:[ -]?[A-Za-z0-9]){11,30})\b")
_BSB_CONTEXT_RE = re.compile(
    r"(?i)(?:BSB(?:\s*(?:Number|No\.?|Code)?\s*[:#-]*\s*)|\bBank\s*/\s*BSB\s*[:#-]*\s*)(\d{3}[- .]?\d{3})\b"
)
_BSB_STANDALONE_RE = re.compile(r"(?<!\d)(\d{3}-\d{3})(?!\d)")
_ACCT_CONTEXT_RE = re.compile(
    r"(?i)(?:Account\s+(?:Number|No\.?)|Acct\s*(?:No\.?)?|Acc\s*(?:No\.?)?)\s*[:#]?\s*(\d(?:[ ]?\d){3,15})\b"
)
_BPAY_CRN_CONTEXT_RE = re.compile(
    r"(?is)(?:\bBiller[ \t]+Code(?:[ \t]*:[ \t]*|[ \t]+)\d{3,10}.{0,160}?"
    r"(?:(?<!Your[ \t])\b(?:Customer[ \t]+)?Ref(?:erence)?(?:[ \t]+(?:No\.?|Number))?|\bCRN)"
    r"|\bBPAY[ \t]+(?:Ref(?:erence)?|CRN)|\bCRN)(?:[ \t]*:[ \t]*|[ \t]+)(\d(?:[ \t]?\d){1,19})\b"
)
_NMI_CONTEXT_RE = re.compile(
    r"(?i)(?:National[ \t]+Metering[ \t]+Identifier(?:[ \t]*\(NMI\))?|NMI)(?:[ \t]*[:#][ \t]*|[ \t]+)([A-Z0-9]{10,11})\b"
)
_MIRN_CONTEXT_RE = re.compile(
    r"(?i)(?:MIRN|DPI|Meter[ \t]+Installation[ \t]+Registration[ \t]+Number)(?:[ \t]*[:#][ \t]*|[ \t]+)([A-Z0-9]{10,11})\b"
)
_CARD_CANDIDATE_RE = re.compile(r"(?<!\d)(\d(?:[ -]?\d){12,18})(?!\d)")


class PiiRedactionAbortError(Exception):
    """Fail-closed abort raised when residual PII is detected or redaction fails."""

    def __init__(self, matched_rule_type: str, message: str) -> None:
        super().__init__(message)
        self.matched_rule_type = matched_rule_type


def luhn_check(digits: str) -> bool:
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    rev = digits[::-1]
    for idx, ch in enumerate(rev):
        d = int(ch)
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _mint_safe_nonce(raw_text: str) -> str:
    for _ in range(32):
        nonce = secrets.token_hex(3)
        if f"_{nonce}]" not in raw_text:
            return nonce
    raise PiiRedactionAbortError("nonce_collision", "Unable to mint collision-free nonce")


def _compile_flexible_phrase_regex(phrase: str) -> re.Pattern[str]:
    """Compile a name/phrase regex matching whitespace/newlines between words."""
    tokens = phrase.strip().split()
    escaped = r"\s+".join(re.escape(t) for t in tokens)
    return re.compile(rf"(?i)\b{escaped}\b")


def _build_name_variants(name: str) -> tuple[list[str], list[str]]:
    """Return (unconditional_full_patterns, stopword_guarded_single_tokens)."""
    full_variants: list[str] = []
    guarded_singles: list[str] = []
    cleaned = " ".join(name.strip().split())
    if not cleaned:
        return full_variants, guarded_singles

    parts = cleaned.split()
    if len(parts) >= 2:
        variants = {cleaned, cleaned.replace("'", ""), cleaned.replace("-", " ")}
        first_init = parts[0][0]
        variants.add(f"{first_init}. {' '.join(parts[1:])}")
        variants.add(f"{first_init} {' '.join(parts[1:])}")
        for v in variants:
            full_variants.append(v)
            full_variants.append(f"{v}'s")
        for tok in parts:
            t_clean = tok.strip(".,'\"")
            if len(t_clean) < 3:
                continue
            if t_clean.lower() in COMMON_WORD_STOPWORDS:
                guarded_singles.append(t_clean)
            else:
                full_variants.append(t_clean)
                if "'" in t_clean:
                    full_variants.append(t_clean.replace("'", ""))
    else:
        t_clean = cleaned.strip(".,'\"")
        if t_clean.lower() in COMMON_WORD_STOPWORDS:
            guarded_singles.append(t_clean)
        elif len(t_clean) >= 3:
            full_variants.append(t_clean)
    return full_variants, guarded_singles


def _build_au_address_regex(address: str) -> re.Pattern[str] | None:
    """Build AU-normalized multiline regex matching Unit/4/42 and Street/St variants."""
    cleaned = " ".join(re.split(r"[\r\n,]+", address.strip())).strip()
    if not cleaned:
        return None
    tokens = [t for t in re.split(r"\s+", cleaned) if t]
    if len(tokens) < 2:
        return None

    pattern_parts: list[str] = []
    idx = 0
    if (
        len(tokens) >= 3
        and tokens[0].lower() in {"unit", "u", "apt", "apartment", "flat"}
        and re.match(r"^\d+[A-Za-z]?$", tokens[1])
        and re.match(r"^\d+[A-Za-z]?$", tokens[2])
    ):
        unit_no = re.escape(tokens[1])
        street_no = re.escape(tokens[2])
        pattern_parts.append(
            rf"(?:(?:Unit|Apt|Apartment|Flat|U)\s*{unit_no}[\s,/]+{street_no}|{unit_no}\s*/\s*{street_no})"
        )
        idx = 3
    elif "/" in tokens[0]:
        u_part, s_part = tokens[0].split("/", 1)
        u_digits = re.sub(r"^[Uu]", "", u_part)
        if u_digits and s_part:
            pattern_parts.append(
                rf"(?:(?:Unit|Apt|Apartment|Flat|U)\s*{re.escape(u_digits)}[\s,/]+{re.escape(s_part)}|{re.escape(u_digits)}\s*/\s*{re.escape(s_part)})"
            )
            idx = 1

    while idx < len(tokens):
        tok = tokens[idx].strip(",.")
        low = tok.lower()
        if low in _STREET_SUFFIX_LOOKUP:
            alts = "|".join(re.escape(a) for a in _STREET_SUFFIX_LOOKUP[low])
            pattern_parts.append(rf"(?:{alts})\.?")
        else:
            pattern_parts.append(re.escape(tok))
        idx += 1

    joined = r"[\s,]+".join(pattern_parts)
    return re.compile(rf"(?i)\b{joined}\b")


def _build_phone_regex(phone_val: str) -> re.Pattern[str] | None:
    digits = re.sub(r"\D", "", phone_val)
    if len(digits) < 8:
        return None
    # Normalize AU +61XXXXXXXXX / 61XXXXXXXXX vs 0XXXXXXXXX
    if digits.startswith("61") and len(digits) >= 11:
        local_tail = digits[2:]
        prefix = r"(?:\+?61[\s.-]*(?:\(0\)[\s.-]*)?|\(?0)"
        rest = r"[\s().-]*".join(re.escape(ch) for ch in local_tail)
        return re.compile(rf"(?<!\d){prefix}{rest}(?!\d)")
    if digits.startswith("0") and len(digits) == 10:
        local_tail = digits[1:]
        prefix = r"(?:\+?61[\s.-]*(?:\(0\)[\s.-]*)?|\(?0)"
        rest = r"[\s().-]*".join(re.escape(ch) for ch in local_tail)
        return re.compile(rf"(?<!\d){prefix}{rest}(?!\d)")
    flex_pat = r"[\s().-]*".join(re.escape(ch) for ch in digits)
    return re.compile(rf"(?<!\d){flex_pat}(?!\d)")


@dataclass
class HouseholdPiiContext:
    full_name_variants: list[str] = field(default_factory=list)
    stopword_guarded_names: list[str] = field(default_factory=list)
    property_address: str | None = None
    address_regex: re.Pattern[str] | None = None
    address_street_core: str | None = None
    address_street_core_regex: re.Pattern[str] | None = None
    emails: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    payids: list[str] = field(default_factory=list)
    bsbs: list[str] = field(default_factory=list)
    account_numbers: list[str] = field(default_factory=list)


def load_household_pii_context(conn: sqlite3.Connection) -> HouseholdPiiContext:
    ctx = HouseholdPiiContext()

    house = conn.execute(
        """
        SELECT property_address, house_payid_value, house_bsb, house_account_number,
               landlord_name, landlord_email, landlord_phone
        FROM house_settings WHERE house_id = 'default';
        """
    ).fetchone()
    if house is not None:
        if house["property_address"]:
            addr = str(house["property_address"]).strip()
            ctx.property_address = addr
            ctx.address_regex = _build_au_address_regex(addr)
            # Extract street portion before suburb/state/postcode (handle "Unit 4, 42 Maple Street, Newtown NSW 2042")
            comma_parts = [p.strip() for p in re.split(r"[\r\n]+", addr) if p.strip()]
            first_line = comma_parts[0] if comma_parts else addr
            segments = [s.strip() for s in first_line.split(",") if s.strip()]
            if len(segments) >= 3 and re.match(
                r"^(?:Unit|Apt|Apartment|Flat|U)\s+\d+", segments[0], re.I
            ):
                street_core = f"{segments[0]}, {segments[1]}"
            elif len(segments) >= 2 and not re.search(
                r"\b(?:NSW|VIC|QLD|WA|SA|TAS|ACT|NT)\b", segments[0], re.I
            ):
                street_core = segments[0]
                if re.match(r"^(?:Unit|Apt|Apartment|Flat|U)\s+\d+$", segments[0], re.I):
                    street_core = f"{segments[0]}, {segments[1]}"
            else:
                street_core = first_line
            if len(street_core) >= 5:
                ctx.address_street_core = street_core
                ctx.address_street_core_regex = _build_au_address_regex(street_core)
        if house["house_bsb"]:
            ctx.bsbs.append(re.sub(r"[\s.-]", "", str(house["house_bsb"])))
        if house["house_account_number"]:
            ctx.account_numbers.append(re.sub(r"\s+", "", str(house["house_account_number"])))
        if house["house_payid_value"]:
            ctx.payids.append(str(house["house_payid_value"]).strip())
        if house["landlord_name"]:
            fv, sg = _build_name_variants(str(house["landlord_name"]))
            ctx.full_name_variants.extend(fv)
            ctx.stopword_guarded_names.extend(sg)
        if house["landlord_email"]:
            ctx.emails.append(str(house["landlord_email"]).strip())
        if house["landlord_phone"]:
            ctx.phones.append(str(house["landlord_phone"]).strip())

    res_rows = conn.execute(
        "SELECT full_name, display_name, aliases_json, email, phone, payid_value FROM residents;"
    ).fetchall()
    for r in res_rows:
        for col in ("full_name", "display_name"):
            if r[col]:
                fv, sg = _build_name_variants(str(r[col]))
                ctx.full_name_variants.extend(fv)
                ctx.stopword_guarded_names.extend(sg)
        try:
            aliases = json.loads(r["aliases_json"] or "[]")
        except ValueError:
            aliases = []
        if isinstance(aliases, list):
            for al in aliases:
                if isinstance(al, str) and al.strip():
                    fv, sg = _build_name_variants(al)
                    ctx.full_name_variants.extend(fv)
                    ctx.stopword_guarded_names.extend(sg)
        if r["email"]:
            ctx.emails.append(str(r["email"]).strip())
        if r["phone"]:
            ctx.phones.append(str(r["phone"]).strip())
        if r["payid_value"]:
            ctx.payids.append(str(r["payid_value"]).strip())

    ctx.full_name_variants = sorted(set(ctx.full_name_variants), key=len, reverse=True)
    ctx.stopword_guarded_names = sorted(set(ctx.stopword_guarded_names), key=len, reverse=True)
    ctx.emails = sorted(set(ctx.emails), key=len, reverse=True)
    ctx.phones = sorted(set(ctx.phones), key=len, reverse=True)
    ctx.payids = sorted(set(ctx.payids), key=len, reverse=True)
    ctx.bsbs = sorted(set(ctx.bsbs))
    ctx.account_numbers = sorted(set(ctx.account_numbers), key=len, reverse=True)
    return ctx


@dataclass
class RedactionSession:
    nonce: str
    redacted_text: str
    token_map: dict[str, str]
    redaction_counts: dict[str, int] = field(default_factory=dict)

    def clear(self) -> None:
        self.token_map.clear()


def _register_token(
    token_map: dict[str, str],
    reverse_map: dict[str, str],
    counts: dict[str, int],
    *,
    prefix: str,
    nonce: str,
    raw_value: str,
    normalized_value: str | None = None,
) -> str:
    store_val = normalized_value if normalized_value is not None else raw_value
    key = f"{prefix}:{store_val}"
    if key in reverse_map:
        return reverse_map[key]
    idx = counts.get(prefix, 0) + 1
    counts[prefix] = idx
    token = f"[{prefix}_{idx}_{nonce}]"
    token_map[token] = store_val
    reverse_map[key] = token
    return token


def redact_bill_text(
    raw_text: str,
    ctx: HouseholdPiiContext,
) -> RedactionSession:
    """Apply Layer A (Household DB Dict) and Layer B (Checksum/Pattern) redaction in RAM."""
    nonce = _mint_safe_nonce(raw_text)
    token_map: dict[str, str] = {}
    reverse_map: dict[str, str] = {}
    counts: dict[str, int] = {}
    text = raw_text

    # Layer A1: AU-normalized Property Address (full address first, then street core)
    addr_tok = f"[HOUSE_ADDRESS_{nonce}]"
    if ctx.address_regex is not None:
        text = ctx.address_regex.sub(addr_tok, text)
    if ctx.address_street_core_regex is not None:
        text = ctx.address_street_core_regex.sub(addr_tok, text)

    # Layer A2: Known PayIDs, Emails, Phones, BSBs, Account Numbers
    for payid in ctx.payids:
        if payid:
            tok = _register_token(
                token_map, reverse_map, counts, prefix="PAYID", nonce=nonce, raw_value=payid
            )
            text = re.sub(re.escape(payid), tok, text, flags=re.IGNORECASE)

    for email_val in ctx.emails:
        if email_val:
            tok = _register_token(
                token_map, reverse_map, counts, prefix="EMAIL", nonce=nonce, raw_value=email_val
            )
            text = re.sub(re.escape(email_val), tok, text, flags=re.IGNORECASE)

    for phone_val in ctx.phones:
        phone_re = _build_phone_regex(phone_val)
        if phone_re is not None:
            tok = _register_token(
                token_map, reverse_map, counts, prefix="PHONE", nonce=nonce, raw_value=phone_val
            )
            text = phone_re.sub(tok, text)

    for bsb_val in ctx.bsbs:
        if len(bsb_val) == 6 and bsb_val.isdigit():
            bsb_fmt = f"{bsb_val[:3]}-{bsb_val[3:]}"
            tok = _register_token(
                token_map,
                reverse_map,
                counts,
                prefix="BSB",
                nonce=nonce,
                raw_value=bsb_fmt,
                normalized_value=bsb_fmt,
            )
            pat = rf"(?<!\d){re.escape(bsb_val[:3])}[- .]?{re.escape(bsb_val[3:])}(?!\d)"
            text = re.sub(pat, tok, text)

    for acct_val in ctx.account_numbers:
        if acct_val.isdigit() and 4 <= len(acct_val) <= 16:
            tok = _register_token(
                token_map,
                reverse_map,
                counts,
                prefix="ACCT",
                nonce=nonce,
                raw_value=acct_val,
                normalized_value=acct_val,
            )
            flex_acct = r"[ ]?".join(re.escape(c) for c in acct_val)
            text = re.sub(rf"(?<!\d){flex_acct}(?!\d)", tok, text)

    # Layer A3: Resident & landlord names (multiline whitespace + Common-Word Stopword Guard)
    for name_var in ctx.full_name_variants:
        tok = _register_token(
            token_map, reverse_map, counts, prefix="RESIDENT", nonce=nonce, raw_value=name_var
        )
        name_re = _compile_flexible_phrase_regex(name_var)
        text = name_re.sub(tok, text)

    for sw_name in ctx.stopword_guarded_names:
        tok = _register_token(
            token_map, reverse_map, counts, prefix="RESIDENT", nonce=nonce, raw_value=sw_name
        )
        anchored_pat = re.compile(rf"(?i)({_CONTEXT_NAME_PREFIX_PATTERN})({re.escape(sw_name)})\b")

        def _repl_guarded(m: re.Match[str], replacement: str = tok) -> str:
            return f"{m.group(1)}{replacement}"

        text = anchored_pat.sub(_repl_guarded, text)

    # Layer B1: ISO 13616 IBAN + Mod-97-10 (case-insensitive & hyphen/space normalized)
    def _repl_iban(m: re.Match[str]) -> str:
        raw_iban = m.group(1)
        norm_iban = re.sub(r"[\s-]+", "", raw_iban).upper()
        if not verify_iban_mod97(norm_iban):
            return raw_iban
        return _register_token(
            token_map,
            reverse_map,
            counts,
            prefix="IBAN",
            nonce=nonce,
            raw_value=raw_iban,
            normalized_value=norm_iban,
        )

    text = _IBAN_CANDIDATE_RE.sub(_repl_iban, text)

    # Layer B2: Separate BSB and Account Number
    def _repl_bsb_ctx(m: re.Match[str]) -> str:
        raw_bsb = m.group(1)
        digits = re.sub(r"[\s.-]", "", raw_bsb)
        norm_bsb = f"{digits[:3]}-{digits[3:]}"
        tok = _register_token(
            token_map,
            reverse_map,
            counts,
            prefix="BSB",
            nonce=nonce,
            raw_value=raw_bsb,
            normalized_value=norm_bsb,
        )
        full = m.group(0)
        return full[: m.start(1) - m.start(0)] + tok

    text = _BSB_CONTEXT_RE.sub(_repl_bsb_ctx, text)
    text = _BSB_STANDALONE_RE.sub(
        lambda m: _register_token(
            token_map,
            reverse_map,
            counts,
            prefix="BSB",
            nonce=nonce,
            raw_value=m.group(1),
            normalized_value=m.group(1),
        ),
        text,
    )

    def _repl_acct_ctx(m: re.Match[str]) -> str:
        raw_acct = m.group(1)
        norm_acct = re.sub(r"\s+", "", raw_acct)
        if not (4 <= len(norm_acct) <= 16):
            return m.group(0)
        tok = _register_token(
            token_map,
            reverse_map,
            counts,
            prefix="ACCT",
            nonce=nonce,
            raw_value=raw_acct,
            normalized_value=norm_acct,
        )
        full = m.group(0)
        return full[: m.start(1) - m.start(0)] + tok

    text = _ACCT_CONTEXT_RE.sub(_repl_acct_ctx, text)

    # Layer B3: BPAY CRN (Biller Code stays unmasked as non-PII vendor metadata)
    def _repl_crn(m: re.Match[str]) -> str:
        raw_crn = m.group(1)
        norm_crn = re.sub(r"\s+", "", raw_crn)
        tok = _register_token(
            token_map,
            reverse_map,
            counts,
            prefix="BPAY_CRN",
            nonce=nonce,
            raw_value=raw_crn,
            normalized_value=norm_crn,
        )
        full = m.group(0)
        return full[: m.start(1) - m.start(0)] + tok

    text = _BPAY_CRN_CONTEXT_RE.sub(_repl_crn, text)

    # Layer B4: NMI & MIRN/DPI
    def _repl_nmi(m: re.Match[str]) -> str:
        val = m.group(1).upper()
        tok = _register_token(
            token_map, reverse_map, counts, prefix="NMI", nonce=nonce, raw_value=val
        )
        full = m.group(0)
        return full[: m.start(1) - m.start(0)] + tok

    def _repl_mirn(m: re.Match[str]) -> str:
        val = m.group(1).upper()
        tok = _register_token(
            token_map, reverse_map, counts, prefix="MIRN", nonce=nonce, raw_value=val
        )
        full = m.group(0)
        return full[: m.start(1) - m.start(0)] + tok

    text = _NMI_CONTEXT_RE.sub(_repl_nmi, text)
    text = _MIRN_CONTEXT_RE.sub(_repl_mirn, text)

    # Layer B5: Luhn-valid payment cards (never re-hydrated)
    def _repl_card(m: re.Match[str]) -> str:
        raw_card = m.group(1)
        digits = re.sub(r"[\s-]", "", raw_card)
        if not luhn_check(digits):
            return raw_card
        return _register_token(
            token_map, reverse_map, counts, prefix="CARD", nonce=nonce, raw_value=raw_card
        )

    text = _CARD_CANDIDATE_RE.sub(_repl_card, text)

    # Layer B6: Generic emails & AU phones
    text = _EMAIL_RE.sub(
        lambda m: _register_token(
            token_map, reverse_map, counts, prefix="EMAIL", nonce=nonce, raw_value=m.group(0)
        ),
        text,
    )
    text = _AU_PHONE_RE.sub(
        lambda m: _register_token(
            token_map, reverse_map, counts, prefix="PHONE", nonce=nonce, raw_value=m.group(0)
        ),
        text,
    )

    return RedactionSession(
        nonce=nonce, redacted_text=text, token_map=token_map, redaction_counts=counts
    )


def scan_residual_leaks(
    redacted_text: str,
    ctx: HouseholdPiiContext,
) -> str | None:
    """Independent residual leak scanner run BEFORE opening any outbound Cloud LLM TLS socket."""
    # 1. Full & street-core AU property address check
    if ctx.address_regex is not None and ctx.address_regex.search(redacted_text):
        return "household_address"
    if ctx.address_street_core_regex is not None and ctx.address_street_core_regex.search(
        redacted_text
    ):
        return "household_address"

    # 2. Full / non-stopword resident names (across spaces/newlines) & stopword-guarded names
    for name_var in ctx.full_name_variants:
        if _compile_flexible_phrase_regex(name_var).search(redacted_text):
            return "resident_name"

    for sw_name in ctx.stopword_guarded_names:
        pat = re.compile(rf"(?i){_CONTEXT_NAME_PREFIX_PATTERN}{re.escape(sw_name)}\b")
        if pat.search(redacted_text):
            return "resident_name_contextual"

    # 3. Household PayIDs, emails, phones, BSBs, account numbers
    for payid_val in ctx.payids:
        if payid_val and payid_val.lower() in redacted_text.lower():
            return "household_payid"
    for email_val in ctx.emails:
        if email_val and email_val.lower() in redacted_text.lower():
            return "household_email"
    if _EMAIL_RE.search(redacted_text):
        return "generic_email"
    for phone_val in ctx.phones:
        phone_re = _build_phone_regex(phone_val)
        if phone_re is not None and phone_re.search(redacted_text):
            return "household_phone"
    if _AU_PHONE_RE.search(redacted_text):
        return "au_phone"
    for bsb_val in ctx.bsbs:
        if len(bsb_val) == 6 and re.search(
            rf"(?<!\d){re.escape(bsb_val[:3])}[- .]?{re.escape(bsb_val[3:])}(?!\d)",
            redacted_text,
        ):
            return "household_bsb"
    if _BSB_CONTEXT_RE.search(redacted_text) or _BSB_STANDALONE_RE.search(redacted_text):
        return "bsb_pattern"
    for acct_val in ctx.account_numbers:
        if len(acct_val) >= 4:
            flex = r"[ ]?".join(re.escape(c) for c in acct_val)
            if re.search(rf"(?<!\d){flex}(?!\d)", redacted_text):
                return "household_account_number"
    if _ACCT_CONTEXT_RE.search(redacted_text):
        return "account_number_context"

    # 4. BPAY CRN, NMI, MIRN/DPI
    if _BPAY_CRN_CONTEXT_RE.search(redacted_text):
        return "bpay_crn"
    if _NMI_CONTEXT_RE.search(redacted_text):
        return "nmi"
    if _MIRN_CONTEXT_RE.search(redacted_text):
        return "mirn_dpi"

    # 5. Luhn-valid cards & Mod-97-valid IBANs
    for m in _CARD_CANDIDATE_RE.finditer(redacted_text):
        digits = re.sub(r"[\s-]", "", m.group(1))
        if luhn_check(digits):
            return "luhn_payment_card"

    for m in _IBAN_CANDIDATE_RE.finditer(redacted_text):
        norm = re.sub(r"[\s-]+", "", m.group(1)).upper()
        if verify_iban_mod97(norm):
            return "mod97_iban"

    return None


def redact_and_verify_for_cloud(
    raw_text: str,
    *,
    conn: sqlite3.Connection,
    audit: AuditLogger | None = None,
    bill_id: str = "pending_cloud_extract",
) -> RedactionSession:
    """Fail-closed PII gateway entry point: redacts text and runs independent leak scan."""
    try:
        ctx = load_household_pii_context(conn)
        session = redact_bill_text(raw_text, ctx)
        leak_rule = scan_residual_leaks(session.redacted_text, ctx)
    except PiiRedactionAbortError as exc:
        _record_redaction_abort_audit(
            conn, audit, bill_id=bill_id, matched_rule_type=exc.matched_rule_type
        )
        raise
    except Exception as exc:
        _record_redaction_abort_audit(
            conn, audit, bill_id=bill_id, matched_rule_type="gateway_exception"
        )
        raise PiiRedactionAbortError(
            "gateway_exception", f"PII gateway failed closed: {exc}"
        ) from exc

    if leak_rule is not None:
        session.clear()
        _record_redaction_abort_audit(conn, audit, bill_id=bill_id, matched_rule_type=leak_rule)
        raise PiiRedactionAbortError(
            leak_rule,
            f"Residual PII leak detected ({leak_rule}); outbound Cloud LLM call aborted",
        )
    return session


def _record_redaction_abort_audit(
    conn: sqlite3.Connection,
    audit: AuditLogger | None,
    *,
    bill_id: str,
    matched_rule_type: str,
) -> None:
    if audit is None:
        return
    with contextlib.suppress(Exception):
        audit.log_event(
            conn,
            actor_ha_user_id=None,
            actor_resident_id=None,
            actor_display_name="pii_gateway",
            auth_channel="system_scheduler",
            action="PII_REDACTION_ABORT",
            entity_type="bill",
            entity_id=bill_id,
            diff={"bill_id": bill_id, "matched_rule_type": matched_rule_type},
        )


def build_redacted_wire_schema(strict_schema: dict[str, Any], nonce: str) -> dict[str, Any]:
    """Derive ephemeral Redacted-Wire JSON Schema allowing per-request nonce tokens on 8 fields."""
    if not re.fullmatch(r"[a-f0-9]{6}", nonce):
        raise ValueError("Invalid 6-hex nonce")
    wire = copy.deepcopy(strict_schema)
    props = wire["properties"]

    pr_props = props["payment_refs"]["properties"]
    pr_props["bpay_crn"]["pattern"] = rf"^(\[BPAY_CRN_\d+_{nonce}\]|\d{{2,20}})$"
    pr_props["bsb"]["pattern"] = rf"^(\[BSB_\d+_{nonce}\]|\d{{3}}-?\d{{3}})$"
    pr_props["account_number"]["pattern"] = rf"^(\[ACCT_\d+_{nonce}\]|\d{{4,16}})$"
    pr_props["iban"]["pattern"] = rf"^(\[IBAN_\d+_{nonce}\]|[A-Z]{{2}}\d{{2}}[A-Z0-9]{{11,30}})$"
    pr_props["payid_value"].pop("minLength", None)
    pr_props["payid_value"].pop("maxLength", None)
    pr_props["payid_value"]["pattern"] = rf"^(\[(?:PAYID|EMAIL|PHONE)_\d+_{nonce}\]|.{{3,256}})$"

    ui_props = props["utility_identifiers"]["properties"]
    ui_props["nmi"]["pattern"] = rf"^(\[NMI_\d+_{nonce}\]|[A-Z0-9]{{10,11}})$"
    ui_props["mirn_dpi"]["pattern"] = rf"^(\[MIRN_\d+_{nonce}\]|[A-Z0-9]{{10,11}})$"
    ui_props["account_ref"].pop("minLength", None)
    ui_props["account_ref"].pop("maxLength", None)
    ui_props["account_ref"]["pattern"] = rf"^(\[ACCT_\d+_{nonce}\]|.{{1,64}})$"

    return wire


_ALLOWLISTED_PAYMENT_REF_FIELDS = frozenset(
    {"bpay_crn", "bsb", "account_number", "payid_value", "iban"}
)
_ALLOWLISTED_UTILITY_ID_FIELDS = frozenset({"nmi", "mirn_dpi", "account_ref"})
_TOKEN_PREFIX_RE = re.compile(r"^\[([A-Z0-9_]+)_\d+_[a-f0-9]{6}\]$")
_REHYDRATABLE_PREFIXES = frozenset(
    {"BSB", "ACCT", "BPAY_CRN", "IBAN", "PAYID", "NMI", "MIRN", "ACCOUNT_NUM"}
)


def rehydrate_extracted_bill(
    payload: dict[str, Any],
    token_map: dict[str, str],
) -> dict[str, Any]:
    """Strictly re-hydrate ONLY allowlisted payment/utility fields with payment/utility token prefixes."""
    rehydrated = copy.deepcopy(payload)

    def _rehydrate_value(val: Any) -> Any:
        if not isinstance(val, str):
            return val
        m = _TOKEN_PREFIX_RE.fullmatch(val)
        if m is None:
            return val
        prefix = m.group(1)
        if prefix not in _REHYDRATABLE_PREFIXES:
            return val
        return token_map.get(val, val)

    payment_refs = rehydrated.get("payment_refs")
    if isinstance(payment_refs, dict):
        for key in _ALLOWLISTED_PAYMENT_REF_FIELDS:
            if key in payment_refs:
                payment_refs[key] = _rehydrate_value(payment_refs[key])

    utility_ids = rehydrated.get("utility_identifiers")
    if isinstance(utility_ids, dict):
        for key in _ALLOWLISTED_UTILITY_ID_FIELDS:
            if key in utility_ids:
                utility_ids[key] = _rehydrate_value(utility_ids[key])

    source_meta = rehydrated.get("source_metadata")
    if isinstance(source_meta, dict):
        source_meta["pii_redacted"] = True
    else:
        rehydrated["source_metadata"] = {"pii_redacted": True}

    return rehydrated
