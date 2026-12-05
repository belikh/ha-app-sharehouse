"""Stage 2 deterministic payment QR decoder (EPC069-12 Mod-97-10 & Swiss QR-bill Mod-10)."""

from __future__ import annotations

import asyncio
import io
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from PIL import Image

_IBAN_RE = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$")
_QRR_RE = re.compile(r"^\d{27}$")
_MOD10_TABLE = (0, 9, 4, 6, 8, 2, 7, 1, 3, 5)


def verify_iban_mod97(iban: str) -> bool:
    """Validate ISO 13616 IBAN using ISO 7064 Mod-97-10 checksum."""
    cleaned = re.sub(r"\s+", "", iban).upper()
    if not _IBAN_RE.fullmatch(cleaned):
        return False
    rearranged = cleaned[4:] + cleaned[:4]
    digits_str = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    rem = 0
    for ch in digits_str:
        rem = (rem * 10 + int(ch)) % 97
    return rem == 1


def verify_swiss_qrr_mod10(qrr: str) -> bool:
    """Validate Swiss Payment Standards (SPS 2.0) 27-digit QRR recursive Mod-10 check digit."""
    cleaned = re.sub(r"\s+", "", qrr)
    if not _QRR_RE.fullmatch(cleaned):
        return False
    carry = 0
    for ch in cleaned[:-1]:
        carry = _MOD10_TABLE[(carry + int(ch)) % 10]
    expected_check = (10 - carry) % 10
    return int(cleaned[-1]) == expected_check


def is_swiss_qr_iban(iban: str) -> bool:
    """Check whether a valid Swiss/Liechtenstein IBAN has IID in QR-IBAN range 30000-31999."""
    cleaned = re.sub(r"\s+", "", iban).upper()
    if len(cleaned) < 9 or not cleaned.startswith(("CH", "LI")):
        return False
    iid_str = cleaned[4:9]
    if not iid_str.isdigit():
        return False
    iid = int(iid_str)
    return 30000 <= iid <= 31999


def _parse_decimal_cents(raw: str) -> int | None:
    cleaned = raw.strip().replace(",", ".")
    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned) * Decimal(100)
        if dec != dec.to_integral_value():
            return None
        return int(dec)
    except (InvalidOperation, ValueError):
        return None


@dataclass(frozen=True)
class DecodedQrBill:
    qr_format: Literal["epc_qr", "swiss_qr_bill"]
    vendor_name: str
    currency: str
    amount_cents: int
    iban: str
    epc_qr_ref: str | None = None
    qrr_ref: str | None = None
    is_zero_notification: bool = False


def parse_epc_qr_payload(payload: str) -> DecodedQrBill | None:
    """Parse and checksum-verify EPC069-12 v3.1 GiroCode payload."""
    lines = payload.replace("\r\n", "\n").split("\n")
    if len(lines) < 10 or lines[0].strip() != "BCD":
        return None
    if lines[1].strip() not in {"001", "002"}:
        return None
    if lines[3].strip() != "SCT":
        return None

    vendor_name = lines[5].strip()
    iban = re.sub(r"\s+", "", lines[6].strip()).upper()
    if not vendor_name or not verify_iban_mod97(iban):
        return None

    amt_raw = lines[7].strip().upper()
    if not amt_raw.startswith("EUR"):
        return None
    cents = _parse_decimal_cents(amt_raw[3:])
    if cents is None or cents < 0:
        return None

    remittance_struct = lines[9].strip() if len(lines) > 9 else ""
    remittance_unstruct = lines[10].strip() if len(lines) > 10 else ""
    ref = remittance_struct or remittance_unstruct or None
    if ref and len(ref) > 140:
        ref = ref[:140]

    return DecodedQrBill(
        qr_format="epc_qr",
        vendor_name=vendor_name[:200],
        currency="EUR",
        amount_cents=cents,
        iban=iban,
        epc_qr_ref=ref,
        is_zero_notification=(cents == 0),
    )


def parse_swiss_qr_bill_payload(payload: str) -> DecodedQrBill | None:
    """Parse and checksum-verify Swiss QR-bill (SPS 2.0) payload."""
    lines = payload.replace("\r\n", "\n").split("\n")
    if len(lines) < 31 or lines[0].strip() != "SPC" or lines[1].strip() != "0200":
        return None

    iban = re.sub(r"\s+", "", lines[3].strip()).upper()
    if not verify_iban_mod97(iban):
        return None

    vendor_name = lines[5].strip()
    if not vendor_name:
        return None

    amt_str = lines[18].strip()
    currency = lines[19].strip().upper()
    if currency not in {"CHF", "EUR"}:
        return None

    if amt_str:
        cents = _parse_decimal_cents(amt_str)
        if cents is None or cents < 0:
            return None
    else:
        cents = 0

    ref_type = lines[27].strip().upper()
    ref_val = re.sub(r"\s+", "", lines[28].strip())
    additional_info = lines[29].strip() if len(lines) > 29 else ""

    qrr_ref: str | None = None
    epc_qr_ref: str | None = None
    if ref_type == "QRR":
        if not is_swiss_qr_iban(iban):
            return None
        if not verify_swiss_qrr_mod10(ref_val):
            return None
        qrr_ref = ref_val
    elif ref_type == "SCOR":
        if not ref_val:
            return None
        epc_qr_ref = ref_val[:140]
    elif ref_type == "NON":
        if additional_info:
            epc_qr_ref = additional_info[:140]
    else:
        return None

    is_zero = cents == 0 or "do not use for payment" in additional_info.lower()
    return DecodedQrBill(
        qr_format="swiss_qr_bill",
        vendor_name=vendor_name[:200],
        currency=currency,
        amount_cents=cents,
        iban=iban,
        epc_qr_ref=epc_qr_ref,
        qrr_ref=qrr_ref,
        is_zero_notification=is_zero,
    )


def parse_payment_qr_payload(payload: str) -> DecodedQrBill | None:
    """Dispatch raw QR string to EPC069-12 or Swiss QR-bill parser."""
    if payload.startswith("BCD"):
        return parse_epc_qr_payload(payload)
    if payload.startswith("SPC"):
        return parse_swiss_qr_bill_payload(payload)
    return None


def decode_qr_strings_from_image(image: Image.Image) -> list[str]:
    """Decode raw QR strings from a PIL Image via pyzbar or zxing-cpp."""
    results: list[str] = []
    try:
        from pyzbar import pyzbar
    except (ImportError, OSError):
        pyzbar = None

    if pyzbar is not None:
        try:
            for item in pyzbar.decode(image):
                raw = item.data.decode("utf-8", errors="replace")
                if raw:
                    results.append(raw)
        except Exception:
            pass
    if not results:
        try:
            import zxingcpp  # type: ignore[import-not-found]
        except (ImportError, OSError):
            zxingcpp = None
        if zxingcpp is not None:
            try:
                for item in zxingcpp.read_barcodes(image):
                    if getattr(item, "text", None):
                        results.append(str(item.text))
            except Exception:
                pass
    return results


def decode_payment_qr_from_bytes(
    raw_bytes: bytes,
    *,
    is_pdf: bool,
    max_pages: int = 3,
    issue_date: str | None = None,
) -> dict[str, Any] | None:
    """Scan PDF pages (via pypdfium2) or image bytes for valid EPC/Swiss payment QR codes."""
    qr_strings: list[str] = []
    if is_pdf:
        import pypdfium2

        pdf = pypdfium2.PdfDocument(raw_bytes)
        try:
            for idx in range(min(len(pdf), max_pages)):
                page = pdf[idx]
                bitmap = page.render(scale=2.0)
                pil_img = bitmap.to_pil()
                qr_strings.extend(decode_qr_strings_from_image(pil_img))
                if qr_strings:
                    break
        finally:
            pdf.close()
    else:
        from PIL import Image

        with Image.open(io.BytesIO(raw_bytes)) as img:
            qr_strings.extend(decode_qr_strings_from_image(img))

    for payload in qr_strings:
        decoded = parse_payment_qr_payload(payload)
        if decoded is not None:
            today_str = issue_date or date.today().isoformat()
            return {
                "schema_version": "1.0.0",
                "vendor_name": decoded.vendor_name,
                "category": "other",
                "currency": decoded.currency,
                "issue_date": today_str,
                "due_date": None,
                "period_start": None,
                "period_end": None,
                "new_charges_cents": decoded.amount_cents,
                "previous_balance_cents": 0,
                "payments_received_cents": 0,
                "adjustments_credits_cents": 0,
                "tax_cents": 0,
                "total_amount_due_cents": decoded.amount_cents,
                "meter_read_type": "not_applicable",
                "payment_method": "manual",
                "extraction_tier": "qr_deterministic",
                "confidence_score": 1.0,
                "validation_status": "PASS",
                "payment_refs": {
                    "iban": decoded.iban,
                    "epc_qr_ref": decoded.epc_qr_ref,
                    "qrr_ref": decoded.qrr_ref,
                },
                "source_metadata": {
                    "qr_format": decoded.qr_format,
                    "ocr_engine": "none",
                },
            }
    return None


async def decode_payment_qr_async(
    raw_bytes: bytes,
    *,
    is_pdf: bool,
    semaphore: asyncio.Semaphore | None = None,
    max_pages: int = 3,
    issue_date: str | None = None,
) -> dict[str, Any] | None:
    """Async wrapper gating PDF QR rasterization behind shared Semaphore(1) + to_thread."""
    if is_pdf and semaphore is not None:
        async with semaphore:
            return await asyncio.to_thread(
                decode_payment_qr_from_bytes,
                raw_bytes,
                is_pdf=is_pdf,
                max_pages=max_pages,
                issue_date=issue_date,
            )
    return await asyncio.to_thread(
        decode_payment_qr_from_bytes,
        raw_bytes,
        is_pdf=is_pdf,
        max_pages=max_pages,
        issue_date=issue_date,
    )
