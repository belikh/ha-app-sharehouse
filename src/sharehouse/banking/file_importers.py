"""Tier 3 Universal $0 Statement Importers: OFX/QFX, 7 AU CSV presets (incl. CBA), QIF & PDF eStatements."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pdfplumber
import pikepdf
import pypdfium2 as pdfium  # noqa: F401 - Apache-2.0 rasterization capability check

from sharehouse.banking.base import AdapterCapability, AdapterTier, TransactionSource
from sharehouse.banking.dedup import compute_api_dedup_hash, compute_file_dedup_hashes

_BPAY_TEXT_RE = re.compile(
    r"bpay\b.*?(?:biller(?:\s*code)?[:\s]*)?(\d{3,10})\b.*?(?:crn[:\s]*|ref[:\s]*)?(\d{2,20})?",
    re.IGNORECASE,
)


def _money_str_to_cents(raw: str) -> int:
    """Convert decimal currency string (e.g. '-$1,250.50' or '+250.00') via Decimal (zero floats)."""
    cleaned = raw.strip().replace("$", "").replace(",", "").replace(" ", "")
    if not cleaned:
        raise ValueError("Empty money value")
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    d = Decimal(cleaned)
    return int((d * 100).quantize(Decimal("1")))


def _parse_au_date(raw: str) -> str:
    s = raw.strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d %b %y", "%d %b %Y", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    # ISO 8601 timestamp (e.g. Up Bank CSV)
    norm = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    return datetime.fromisoformat(norm).date().isoformat()


def _infer_file_rail_and_bpay(desc: str) -> tuple[str, str | None, str | None]:
    lower = desc.casefold()
    if "bpay" in lower:
        m = _BPAY_TEXT_RE.search(desc)
        if m:
            return "bpay", m.group(1), (m.group(2) if m.group(2) else None)
        return "bpay", None, None
    if "osko" in lower or "fast transfer" in lower or "sh-20" in lower:
        return "npp_osko", None, None
    if "payid" in lower:
        return "payid", None, None
    if "direct debit" in lower or "dd " in lower:
        return "becs_direct_debit", None, None
    if "payto" in lower:
        return "payto", None, None
    if "visa" in lower or "mastercard" in lower or "eftpos" in lower or "card" in lower:
        return "card", None, None
    return "unknown", None, None


# ---------------------------------------------------------------------------
# OFX / QFX Importer
# ---------------------------------------------------------------------------


def _parse_ofx_datetime(raw: str) -> str:
    digits = re.match(r"^(\d{8})(\d{6})?", raw.strip())
    if not digits:
        raise ValueError(f"Invalid OFX DTPOSTED: {raw!r}")
    d_part = digits.group(1)
    t_part = digits.group(2) or "000000"
    dt = datetime.strptime(d_part + t_part, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_sgml_blocks(text: str) -> list[dict[str, str]]:
    blocks: list[dict[str, str]] = []
    for m in re.finditer(r"<STMTTRN>(.*?)</STMTTRN>", text, re.DOTALL | re.IGNORECASE):
        chunk = m.group(1)
        fields: dict[str, str] = {}
        for line_m in re.finditer(r"<([A-Z0-9_]+)>\s*([^<\r\n]+)", chunk, re.IGNORECASE):
            fields[line_m.group(1).upper()] = line_m.group(2).strip()
        if fields:
            blocks.append(fields)
    if blocks:
        return blocks

    # Headerless SGML without </STMTTRN> closing tags
    parts = re.split(r"<STMTTRN>", text, flags=re.IGNORECASE)
    for part in parts[1:]:
        fields = {}
        for line_m in re.finditer(r"<([A-Z0-9_]+)>\s*([^<\r\n]+)", part, re.IGNORECASE):
            tag = line_m.group(1).upper()
            if tag == "BANKTRANLIST":
                break
            fields[tag] = line_m.group(2).strip()
        if "FITID" in fields and "TRNAMT" in fields:
            blocks.append(fields)
    return blocks


def parse_ofx_bytes(
    *,
    account_id: str,
    content: bytes,
    currency: str = "AUD",
    file_sha256: str | None = None,
) -> list[dict[str, Any]]:
    text = content.decode("utf-8", errors="replace")
    sha = file_sha256 or hashlib.sha256(content).hexdigest()
    tx_dicts: list[dict[str, str]] = []

    # Try XML first if well-formed
    xml_start = text.find("<OFX>")
    if xml_start != -1 and "</OFX>" in text:
        try:
            root = ET.fromstring(text[xml_start:])
            for node in root.iter("STMTTRN"):
                fields = {child.tag.upper(): (child.text or "").strip() for child in node}
                if fields:
                    tx_dicts.append(fields)
        except ET.ParseError:
            tx_dicts = []

    if not tx_dicts:
        tx_dicts = _extract_sgml_blocks(text)

    events: list[dict[str, Any]] = []
    for idx, fields in enumerate(tx_dicts):
        fitid = fields.get("FITID")
        if not fitid:
            continue
        amt_cents = _money_str_to_cents(fields["TRNAMT"])
        if amt_cents == 0:
            continue
        direction = "credit" if amt_cents > 0 else "debit"
        name = fields.get("NAME") or None
        memo = fields.get("MEMO") or None
        desc = " ".join(x for x in (name, memo) if x) or "OFX Transaction"
        occurred_at = _parse_ofx_datetime(fields.get("DTPOSTED", "19700101"))
        rail, biller, crn = _infer_file_rail_and_bpay(desc)

        events.append(
            {
                "schema_version": "1.0.0",
                "event_id": str(uuid.uuid4()),
                "external_tx_id": fitid,
                "dedup_hash": compute_api_dedup_hash("ofx_import", account_id, fitid),
                "source_adapter": "ofx_import",
                "trust_level": "authoritative_file",
                "status": "SETTLED",
                "account_id": account_id,
                "direction": direction,
                "amount_cents": abs(amt_cents),
                "currency": currency.upper(),
                "occurred_at": occurred_at,
                "settled_at": occurred_at,
                "running_balance_cents": None,
                "counterparty_name": name[:256] if name else None,
                "description": desc[:1024],
                "payment_rail": rail,
                "bpay_biller_code": biller,
                "bpay_crn": crn,
                "osko_reference": memo[:280] if memo else None,
                "visibility_scope": "PRIVATE_QUARANTINE",
                "payid_hint": None,
                "raw_text": desc[:2048],
                "occurrence_index": 0,
                "email_auth": None,
                "upgraded_from_event_id": None,
                "source_metadata": {
                    "import_file_sha256": sha,
                    "import_row_number": idx + 1,
                },
            }
        )
    return events


class OfxImportAdapter(TransactionSource):
    adapter_id = "ofx_import"
    tier = AdapterTier.TIER_3_NON_API
    default_trust_level = "authoritative_file"
    capabilities = frozenset(
        {
            AdapterCapability.BATCH_FILE_IMPORT,
            AdapterCapability.FULL_280_CHAR_NPP_MEMO,
            AdapterCapability.ZERO_COST,
        }
    )

    async def health_check(self) -> dict[str, str]:
        return {"status": "ok", "adapter": self.adapter_id}

    async def list_accounts(self) -> list[dict[str, Any]]:
        return []

    async def parse_file(
        self,
        account_id: str,
        filename: str,
        content: bytes,
        preset: str | None = None,
    ) -> list[dict[str, Any]]:
        return parse_ofx_bytes(account_id=account_id, content=content)


# ---------------------------------------------------------------------------
# 7 AU CSV Presets + QIF Importer
# ---------------------------------------------------------------------------


def detect_csv_preset(text: str) -> str:
    """Auto-detect one of the 7 Australian bank CSV presets."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return "custom"
    first_row = next(csv.reader([lines[0]]))
    header_lower = [c.strip().casefold() for c in first_row]

    # Headerless CommBank 4-column format: DD/MM/YYYY, amount, description, balance
    if len(first_row) == 4 and re.fullmatch(r"\d{2}/\d{2}/\d{4}", first_row[0].strip()):
        return "cba_netbank_csv"

    hdr_joined = "|".join(header_lower)
    if "debit amount" in hdr_joined and "credit amount" in hdr_joined:
        return "westpac_csv"
    if "total (aud)" in hdr_joined or "settled date" in hdr_joined:
        return "up_csv"
    if "transaction details" in hdr_joined and "merchant name" in hdr_joined:
        return "nab_csv"
    if "original description" in hdr_joined:
        return "macquarie_csv"
    if "credit" in header_lower and "debit" in header_lower and "balance" in header_lower:
        return "ing_csv"
    if "date" in header_lower and "amount" in header_lower and "description" in header_lower:
        if "balance" in header_lower:
            return "cba_netbank_csv"
        return "anz_csv"
    return "custom"


def _parse_csv_rows(
    text: str,
    *,
    preset: str,
    custom_mapping: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []

    raw_rows = list(csv.reader(lines))
    parsed_rows: list[dict[str, Any]] = []

    # Check headerless CBA CSV
    first_is_data = bool(raw_rows and re.fullmatch(r"\d{2}/\d{2}/\d{4}", raw_rows[0][0].strip()))
    if preset == "cba_netbank_csv" and first_is_data:
        for idx, row in enumerate(raw_rows):
            if len(row) < 3:
                continue
            iso_d = _parse_au_date(row[0])
            amt = _money_str_to_cents(row[1])
            if amt == 0:
                continue
            desc = row[2].strip()
            bal = _money_str_to_cents(row[3]) if len(row) >= 4 and row[3].strip() else None
            parsed_rows.append(
                {
                    "iso_date": iso_d,
                    "direction": "credit" if amt > 0 else "debit",
                    "amount_cents": abs(amt),
                    "description": desc,
                    "running_balance_cents": bal,
                    "raw_text": ",".join(row),
                    "row_number": idx + 1,
                }
            )
        # CBA exports reverse-chronological (newest first) -> reverse to oldest-first
        if len(parsed_rows) >= 2 and parsed_rows[0]["iso_date"] > parsed_rows[-1]["iso_date"]:
            parsed_rows.reverse()
        elif len(parsed_rows) >= 2 and parsed_rows[0]["iso_date"] == parsed_rows[-1]["iso_date"]:
            # If same-day running balances show reverse chronological order, reverse
            b0 = parsed_rows[0]["running_balance_cents"]
            b1 = parsed_rows[1]["running_balance_cents"]
            a0 = (
                parsed_rows[0]["amount_cents"]
                if parsed_rows[0]["direction"] == "credit"
                else -parsed_rows[0]["amount_cents"]
            )
            if b0 is not None and b1 is not None and (b1 + a0 == b0) and b0 + a0 != b1:
                parsed_rows.reverse()
        return parsed_rows

    # Headered CSV via DictReader
    reader = csv.DictReader(io.StringIO("\n".join(lines)))
    if not reader.fieldnames:
        return []
    field_map = {f.strip().casefold(): f for f in reader.fieldnames}

    def _get(row: Mapping[str, str], *keys: str) -> str:
        for k in keys:
            orig = field_map.get(k.casefold())
            if orig is not None and row.get(orig) is not None:
                return str(row[orig]).strip()
        return ""

    for idx, drow in enumerate(reader, start=2):
        if preset == "custom" and custom_mapping:
            date_val = _get(drow, custom_mapping.get("date", "date"))
            desc_val = _get(drow, custom_mapping.get("description", "description"))
            amt_val = _get(drow, custom_mapping.get("amount", "amount"))
            bal_val = _get(drow, custom_mapping.get("balance", "balance"))
            amt = _money_str_to_cents(amt_val)
            bal = _money_str_to_cents(bal_val) if bal_val else None
        elif preset == "westpac_csv":
            date_val = _get(drow, "date")
            desc_val = _get(drow, "narrative", "description")
            credit_v = _get(drow, "credit amount", "credit")
            debit_v = _get(drow, "debit amount", "debit")
            if credit_v:
                amt = abs(_money_str_to_cents(credit_v))
            elif debit_v:
                amt = -abs(_money_str_to_cents(debit_v))
            else:
                continue
            bal_val = _get(drow, "balance")
            bal = _money_str_to_cents(bal_val) if bal_val else None
        elif preset == "ing_csv":
            date_val = _get(drow, "date")
            desc_val = _get(drow, "description")
            credit_v = _get(drow, "credit")
            debit_v = _get(drow, "debit")
            if credit_v:
                amt = abs(_money_str_to_cents(credit_v))
            elif debit_v:
                amt = -abs(_money_str_to_cents(debit_v))
            else:
                continue
            bal_val = _get(drow, "balance")
            bal = _money_str_to_cents(bal_val) if bal_val else None
        elif preset == "nab_csv":
            date_val = _get(drow, "date")
            desc_val = " ".join(
                x
                for x in (
                    _get(drow, "transaction details", "details"),
                    _get(drow, "transaction type"),
                    _get(drow, "merchant name"),
                )
                if x
            )
            amt = _money_str_to_cents(_get(drow, "amount"))
            bal_val = _get(drow, "balance")
            bal = _money_str_to_cents(bal_val) if bal_val else None
        elif preset == "macquarie_csv":
            date_val = _get(drow, "transaction date", "date")
            desc_val = " ".join(
                x
                for x in (
                    _get(drow, "original description"),
                    _get(drow, "details", "description"),
                )
                if x
            )
            credit_v = _get(drow, "credit")
            debit_v = _get(drow, "debit")
            if credit_v:
                amt = abs(_money_str_to_cents(credit_v))
            elif debit_v:
                amt = -abs(_money_str_to_cents(debit_v))
            else:
                amt = _money_str_to_cents(_get(drow, "amount"))
            bal_val = _get(drow, "balance")
            bal = _money_str_to_cents(bal_val) if bal_val else None
        elif preset == "up_csv":
            date_val = _get(drow, "time", "date")
            desc_val = " ".join(x for x in (_get(drow, "payee"), _get(drow, "description")) if x)
            amt = _money_str_to_cents(_get(drow, "total (aud)", "amount"))
            bal = None
        else:
            # cba_netbank_csv (headered) or anz_csv
            date_val = _get(drow, "date")
            desc_val = _get(drow, "description", "narrative")
            amt = _money_str_to_cents(_get(drow, "amount"))
            bal_val = _get(drow, "balance")
            bal = _money_str_to_cents(bal_val) if bal_val else None

        if not date_val or amt == 0:
            continue
        parsed_rows.append(
            {
                "iso_date": _parse_au_date(date_val),
                "direction": "credit" if amt > 0 else "debit",
                "amount_cents": abs(amt),
                "description": desc_val or "Bank Transaction",
                "running_balance_cents": bal,
                "raw_text": "|".join(str(v) for v in drow.values()),
                "row_number": idx,
            }
        )

    if len(parsed_rows) >= 2 and parsed_rows[0]["iso_date"] > parsed_rows[-1]["iso_date"]:
        parsed_rows.reverse()
    return parsed_rows


def parse_qif_bytes(content: bytes) -> list[dict[str, Any]]:
    text = content.decode("utf-8", errors="replace")
    rows: list[dict[str, Any]] = []
    cur: dict[str, str] = {}
    for line_no, raw_ln in enumerate(text.splitlines(), start=1):
        ln = raw_ln.strip()
        if not ln or ln.startswith("!"):
            continue
        if ln == "^":
            if "D" in cur and "T" in cur:
                amt = _money_str_to_cents(cur["T"])
                if amt != 0:
                    desc = " ".join(x for x in (cur.get("P"), cur.get("M")) if x) or "QIF"
                    rows.append(
                        {
                            "iso_date": _parse_au_date(cur["D"]),
                            "direction": "credit" if amt > 0 else "debit",
                            "amount_cents": abs(amt),
                            "description": desc,
                            "running_balance_cents": None,
                            "raw_text": desc,
                            "row_number": line_no,
                        }
                    )
            cur = {}
            continue
        cur[ln[0]] = ln[1:].strip()
    return rows


def build_file_events_from_rows(
    *,
    account_id: str,
    rows: list[dict[str, Any]],
    source_adapter: str,
    trust_level: str,
    bank_preset: str,
    file_sha256: str,
    currency: str = "AUD",
) -> list[dict[str, Any]]:
    """Build BankTransactionEvent dicts from chronological rows using composite dedup hash."""
    hashes = compute_file_dedup_hashes(account_id, rows)
    is_settled = trust_level == "authoritative_file"
    events: list[dict[str, Any]] = []

    for row, (dedup_hash, occ_idx) in zip(rows, hashes, strict=True):
        iso_date = str(row["iso_date"])
        ts = f"{iso_date}T00:00:00Z"
        desc = str(row["description"])
        rail, biller, crn = _infer_file_rail_and_bpay(desc)
        osko_ref = desc[:280] if rail in {"npp_osko", "payid"} else None

        events.append(
            {
                "schema_version": "1.0.0",
                "event_id": str(uuid.uuid4()),
                "external_tx_id": None,
                "dedup_hash": dedup_hash,
                "source_adapter": source_adapter,
                "trust_level": trust_level,
                "status": "SETTLED" if is_settled else "PENDING_TENTATIVE",
                "account_id": account_id,
                "direction": row["direction"],
                "amount_cents": int(row["amount_cents"]),
                "currency": currency.upper(),
                "occurred_at": ts,
                "settled_at": ts if is_settled else None,
                "running_balance_cents": row["running_balance_cents"],
                "counterparty_name": None,
                "description": desc[:1024],
                "payment_rail": rail,
                "bpay_biller_code": biller,
                "bpay_crn": crn,
                "osko_reference": osko_ref,
                "visibility_scope": "PRIVATE_QUARANTINE",
                "payid_hint": None,
                "raw_text": str(row.get("raw_text") or desc)[:2048],
                "occurrence_index": occ_idx,
                "email_auth": None,
                "upgraded_from_event_id": None,
                "source_metadata": {
                    "bank_preset": bank_preset,
                    "import_file_sha256": file_sha256,
                    "import_row_number": int(row.get("row_number") or 0),
                },
            }
        )
    return events


class CsvImportAdapter(TransactionSource):
    adapter_id = "csv_import"
    tier = AdapterTier.TIER_3_NON_API
    default_trust_level = "authoritative_file"
    capabilities = frozenset(
        {
            AdapterCapability.BATCH_FILE_IMPORT,
            AdapterCapability.RUNNING_BALANCE_PROVIDED,
            AdapterCapability.ZERO_COST,
        }
    )

    async def health_check(self) -> dict[str, str]:
        return {"status": "ok", "adapter": self.adapter_id}

    async def list_accounts(self) -> list[dict[str, Any]]:
        return []

    async def parse_file(
        self,
        account_id: str,
        filename: str,
        content: bytes,
        preset: str | None = None,
        currency: str = "AUD",
        custom_mapping: Mapping[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        sha = hashlib.sha256(content).hexdigest()
        if filename.lower().endswith(".qif"):
            rows = parse_qif_bytes(content)
            chosen_preset = "qif"
        else:
            text = content.decode("utf-8", errors="replace")
            chosen_preset = preset or detect_csv_preset(text)
            rows = _parse_csv_rows(text, preset=chosen_preset, custom_mapping=custom_mapping)

        return build_file_events_from_rows(
            account_id=account_id,
            rows=rows,
            source_adapter="csv_import",
            trust_level="authoritative_file",
            bank_preset=chosen_preset,
            file_sha256=sha,
            currency=currency,
        )


# ---------------------------------------------------------------------------
# PDF eStatement Importer (pikepdf + pdfplumber + pypdfium2 + Closing-Balance Gate)
# ---------------------------------------------------------------------------

_OPENING_BAL_RE = re.compile(r"opening\s+balance\s*[:\s]*(-?\$?[0-9,]+\.[0-9]{2})", re.IGNORECASE)
_CLOSING_BAL_RE = re.compile(r"closing\s+balance\s*[:\s]*(-?\$?[0-9,]+\.[0-9]{2})", re.IGNORECASE)
_PDF_TX_LINE_RE = re.compile(
    r"^(\d{2}/\d{2}/\d{4}|\d{2}\s+[A-Za-z]{3}\s+\d{2,4})\s+(.+?)\s+([+-]?\$?[0-9,]+\.[0-9]{2})(?:\s+([+-]?\$?[0-9,]+\.[0-9]{2}))?$"
)


def parse_pdf_statement_bytes(
    *,
    account_id: str,
    content: bytes,
    pdf_password: str | None = None,
    currency: str = "AUD",
) -> tuple[list[dict[str, Any]], bool | None]:
    """Extract transactions from PDF eStatement via pikepdf + pdfplumber + closing-balance math gate.

    Returns (events, closing_balance_verified).
    If opening & closing balances mismatch `opening + credits - debits == closing`,
    degrades entire batch to trust_level='unverified_quarantine' and visibility_scope='PRIVATE_QUARANTINE'.
    """
    sha = hashlib.sha256(content).hexdigest()
    pdf_stream = io.BytesIO(content)

    # In-memory decrypt via pikepdf (MPL-2.0) if password-protected
    try:
        with pikepdf.open(pdf_stream, password=pdf_password or "") as pdf:
            unlocked_buf = io.BytesIO()
            pdf.save(unlocked_buf)
            unlocked_buf.seek(0)
    except pikepdf.PasswordError as exc:
        raise ValueError("PDF is password-protected or invalid PDF password supplied") from exc
    except pikepdf.PdfError as exc:
        raise ValueError(f"Invalid or corrupted PDF statement: {exc}") from exc

    full_text_parts: list[str] = []
    rows: list[dict[str, Any]] = []
    try:
        with pdfplumber.open(unlocked_buf) as plumber_pdf:
            for page in plumber_pdf.pages:
                txt = page.extract_text() or ""
                full_text_parts.append(txt)
                for ln_no, raw_ln in enumerate(txt.splitlines(), start=1):
                    m = _PDF_TX_LINE_RE.match(raw_ln.strip())
                    if not m:
                        continue
                    iso_d = _parse_au_date(m.group(1))
                    desc = m.group(2).strip()
                    amt = _money_str_to_cents(m.group(3))
                    if amt == 0:
                        continue
                    bal = _money_str_to_cents(m.group(4)) if m.group(4) else None
                    rows.append(
                        {
                            "iso_date": iso_d,
                            "direction": "credit" if amt > 0 else "debit",
                            "amount_cents": abs(amt),
                            "description": desc,
                            "running_balance_cents": bal,
                            "raw_text": raw_ln.strip(),
                            "row_number": ln_no,
                        }
                    )
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Invalid or corrupted PDF statement: {exc}") from exc

    full_text = "\n".join(full_text_parts)
    open_m = _OPENING_BAL_RE.search(full_text)
    close_m = _CLOSING_BAL_RE.search(full_text)

    closing_verified: bool | None = None
    trust_level = "authoritative_file"
    if open_m and close_m:
        opening_cents = _money_str_to_cents(open_m.group(1))
        closing_cents = _money_str_to_cents(close_m.group(1))
        credits_sum = sum(int(r["amount_cents"]) for r in rows if r["direction"] == "credit")
        debits_sum = sum(int(r["amount_cents"]) for r in rows if r["direction"] == "debit")
        expected_closing = opening_cents + credits_sum - debits_sum
        closing_verified = expected_closing == closing_cents
        if not closing_verified:
            trust_level = "unverified_quarantine"

    events = build_file_events_from_rows(
        account_id=account_id,
        rows=rows,
        source_adapter="pdf_import",
        trust_level=trust_level,
        bank_preset="pdf_estatement",
        file_sha256=sha,
        currency=currency,
    )
    if closing_verified is False:
        for ev in events:
            meta = ev.get("source_metadata") or {}
            meta["closing_balance_mismatch"] = True
            ev["source_metadata"] = meta

    return events, closing_verified


class PdfStatementAdapter(TransactionSource):
    adapter_id = "pdf_import"
    tier = AdapterTier.TIER_3_NON_API
    default_trust_level = "authoritative_file"
    capabilities = frozenset(
        {
            AdapterCapability.BATCH_FILE_IMPORT,
            AdapterCapability.RUNNING_BALANCE_PROVIDED,
            AdapterCapability.ZERO_COST,
        }
    )

    async def health_check(self) -> dict[str, str]:
        return {"status": "ok", "adapter": self.adapter_id}

    async def list_accounts(self) -> list[dict[str, Any]]:
        return []

    async def parse_file(
        self,
        account_id: str,
        filename: str,
        content: bytes,
        preset: str | None = None,
        pdf_password: str | None = None,
        currency: str = "AUD",
    ) -> list[dict[str, Any]]:
        events, _verified = parse_pdf_statement_bytes(
            account_id=account_id,
            content=content,
            pdf_password=pdf_password,
            currency=currency,
        )
        return events


def scan_bank_import_watch_folder(
    conn: sqlite3.Connection,
    watch_dir: Path,
    *,
    default_account_id: str | None = None,
) -> dict[str, int]:
    """Scan /share/sharehouse/bank_imports/ for OFX/QFX/CSV/QIF/PDF files and move to processed/failed."""
    if not watch_dir.exists():
        return {"files_processed": 0, "files_failed": 0}

    from sharehouse.banking.bus import ingest_bank_events

    processed_dir = watch_dir / "processed"
    failed_dir = watch_dir / "failed"
    processed_dir.mkdir(parents=True, exist_ok=True)
    failed_dir.mkdir(parents=True, exist_ok=True)

    target_acct_id = default_account_id
    if target_acct_id is None:
        row = conn.execute(
            "SELECT id, csv_bank_preset, currency FROM bank_accounts WHERE is_active = 1 LIMIT 1;"
        ).fetchone()
        if row is None:
            return {"files_processed": 0, "files_failed": 0}
        target_acct_id = str(row["id"])

    files_ok = 0
    files_err = 0
    for fpath in sorted(watch_dir.iterdir()):
        if not fpath.is_file():
            continue
        ext = fpath.suffix.lower()
        if ext not in {".ofx", ".qfx", ".csv", ".qif", ".pdf"}:
            continue
        try:
            content = fpath.read_bytes()
            if ext in {".ofx", ".qfx"}:
                events = parse_ofx_bytes(account_id=target_acct_id, content=content)
            elif ext == ".pdf":
                events, _ = parse_pdf_statement_bytes(account_id=target_acct_id, content=content)
            else:
                text = content.decode("utf-8", errors="replace")
                if ext == ".qif":
                    rows = parse_qif_bytes(content)
                    preset = "qif"
                else:
                    preset = detect_csv_preset(text)
                    rows = _parse_csv_rows(text, preset=preset)
                events = build_file_events_from_rows(
                    account_id=target_acct_id,
                    rows=rows,
                    source_adapter="csv_import",
                    trust_level="authoritative_file",
                    bank_preset=preset,
                    file_sha256=hashlib.sha256(content).hexdigest(),
                )
            ingest_bank_events(conn, events)
            fpath.rename(processed_dir / fpath.name)
            files_ok += 1
        except Exception as exc:
            dest = failed_dir / fpath.name
            fpath.rename(dest)
            sidecar = failed_dir / f"{fpath.name}.error.json"
            sidecar.write_text(
                json.dumps({"file": fpath.name, "error": str(exc)}),
                encoding="utf-8",
            )
            files_err += 1
    return {"files_processed": files_ok, "files_failed": files_err}
