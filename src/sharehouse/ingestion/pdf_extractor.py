"""Stage 2 HTML sanitizer, forwarded-chain unwrapper, pikepdf unlock & pdfplumber extractor."""

from __future__ import annotations

import html
import io
import re
import sqlite3
from dataclasses import dataclass, field
from email.message import Message
from email.parser import BytesParser
from email.policy import default as email_default_policy
from html.parser import HTMLParser
from typing import Any

from sharehouse.security.vault import SecretVault, VaultLockedError

_NBSP_CHARS = ("\u00a0", "\u202f", "\u2007")
_GARBLED_CID_RE = re.compile(r"(?:\(cid:\d+\)|/uni[0-9A-Fa-f]{4}|\ufffd)")
_FWD_SUBJECT_RE = re.compile(r"^\s*(?:(?:fw|fwd)\s*:\s*)+", re.IGNORECASE)
_INLINE_FWD_HEADER_RE = re.compile(
    r"(?is)-{4,}\s*Forwarded message\s*-{4,}\s*((?:(?:From|Date|Sent|Subject|To)\s*:[^\r\n]+\r?\n?)+)",
)
_OUTLOOK_FWD_HEADER_RE = re.compile(
    r"(?im)^From:\s*(.+?)\r?\n(?:Sent|Date):\s*(.+?)\r?\nTo:\s*(.+?)\r?\nSubject:\s*(.+?)\r?\n"
)


def normalize_nbsp(text: str) -> str:
    for ch in _NBSP_CHARS:
        if ch in text:
            text = text.replace(ch, " ")
    return text


class _SafeTextHtmlParser(HTMLParser):
    """Zero-external-fetch HTML-to-text extractor stripping script/style/iframe/pixels."""

    _SKIP_TAGS = frozenset({"script", "style", "iframe", "object", "embed", "noscript", "svg"})
    _BLOCK_TAGS = frozenset({"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        joined = "".join(self._chunks)
        lines = [normalize_nbsp(ln).strip() for ln in joined.splitlines()]
        return "\n".join(ln for ln in lines if ln)


def sanitize_html_to_text(raw_html: str) -> str:
    """Convert email HTML to clean text without fetching any remote images, CSS, or fonts."""
    parser = _SafeTextHtmlParser()
    parser.feed(raw_html)
    parser.close()
    return html.unescape(parser.get_text())


@dataclass(frozen=True)
class UnwrappedEmailPayload:
    subject: str
    original_from: str | None
    original_date: str | None
    text_body: str
    attachments: list[tuple[str, str, bytes]]


def _decode_part_text(part: Message) -> str:
    raw = part.get_payload(decode=True)
    if not isinstance(raw, (bytes, bytearray)):
        val = part.get_payload()
        return str(val) if isinstance(val, str) else ""
    charset = part.get_content_charset() or "utf-8"
    for enc in (charset, "utf-8", "windows-1252", "iso-8859-1"):
        try:
            return bytes(raw).decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return bytes(raw).decode("utf-8", errors="replace")


def unwrap_email_message(raw_mime: bytes) -> tuple[Message, UnwrappedEmailPayload]:
    """Parse RFC 5322 email, unwrap nested message/rfc822 & inline forwards, sanitize HTML."""
    msg = BytesParser(policy=email_default_policy).parsebytes(raw_mime)

    target_msg: Message = msg
    for part in msg.walk():
        if part.get_content_type() == "message/rfc822":
            payload = part.get_payload()
            if isinstance(payload, list) and payload and isinstance(payload[0], Message):
                target_msg = payload[0]
                break

    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[tuple[str, str, bytes]] = []

    for subpart in target_msg.walk():
        ctype = subpart.get_content_type()
        disp = str(subpart.get_content_disposition() or "").lower()
        filename = subpart.get_filename()
        if subpart.is_multipart():
            continue
        if disp == "attachment" or (filename and ctype not in {"text/plain", "text/html"}):
            data = subpart.get_payload(decode=True)
            if isinstance(data, (bytes, bytearray)) and len(data) > 0:
                attachments.append((filename or "attachment.bin", ctype, bytes(data)))
            continue
        if ctype == "text/plain":
            plain_parts.append(normalize_nbsp(_decode_part_text(subpart)))
        elif ctype == "text/html":
            html_parts.append(sanitize_html_to_text(_decode_part_text(subpart)))

    body_text = "\n".join(p.strip() for p in plain_parts if p.strip())
    if not body_text and html_parts:
        body_text = "\n".join(h for h in html_parts if h)

    raw_subject = str(target_msg.get("Subject") or msg.get("Subject") or "")
    clean_subject = _FWD_SUBJECT_RE.sub("", raw_subject).strip()
    orig_from = str(target_msg.get("From") or "").strip() or None
    orig_date = str(target_msg.get("Date") or "").strip() or None

    # Check inline forwarded headers inside body
    inline_m = _INLINE_FWD_HEADER_RE.search(body_text)
    if inline_m:
        hdr_block = inline_m.group(1)
        from_m = re.search(r"(?im)^From:\s*(.+)$", hdr_block)
        date_m = re.search(r"(?im)^Date:\s*(.+)$", hdr_block)
        subj_m = re.search(r"(?im)^Subject:\s*(.+)$", hdr_block)
        if from_m:
            orig_from = from_m.group(1).strip()
        if date_m:
            orig_date = date_m.group(1).strip()
        if subj_m:
            clean_subject = _FWD_SUBJECT_RE.sub("", subj_m.group(1).strip()).strip()
    else:
        out_m = _OUTLOOK_FWD_HEADER_RE.search(body_text)
        if out_m:
            orig_from = out_m.group(1).strip()
            orig_date = out_m.group(2).strip()
            clean_subject = _FWD_SUBJECT_RE.sub("", out_m.group(4).strip()).strip()

    return msg, UnwrappedEmailPayload(
        subject=clean_subject,
        original_from=orig_from,
        original_date=orig_date,
        text_body=body_text,
        attachments=attachments,
    )


def gather_pdf_password_candidates(
    conn: sqlite3.Connection | None,
    vault: SecretVault | None,
    *,
    vendor_id: str | None = None,
    extra_passwords: list[str] | None = None,
) -> list[str]:
    """Build ordered password candidate list without logging plaintext values."""
    candidates: list[str] = []
    if extra_passwords:
        candidates.extend(p for p in extra_passwords if p)

    if vault is not None:
        try:
            if conn is not None and vendor_id:
                row = conn.execute(
                    "SELECT pdf_password_vault_secret_id FROM vendor_profiles WHERE id = ?;",
                    (vendor_id,),
                ).fetchone()
                if row and row["pdf_password_vault_secret_id"]:
                    candidates.append(
                        vault.get_secret_plaintext(str(row["pdf_password_vault_secret_id"]))
                    )
            for _sid, pw in vault.list_plaintexts_by_category("pdf_password"):
                if pw not in candidates:
                    candidates.append(pw)
        except (VaultLockedError, Exception):
            pass

    if conn is not None:
        house_row = conn.execute(
            "SELECT property_postcode FROM house_settings WHERE house_id = 'default';"
        ).fetchone()
        if house_row and house_row["property_postcode"]:
            pc = str(house_row["property_postcode"]).strip()
            if pc and pc not in candidates:
                candidates.append(pc)
        res_rows = conn.execute("SELECT full_name FROM residents WHERE is_active = 1;").fetchall()
        for r in res_rows:
            parts = str(r["full_name"]).strip().split()
            if parts:
                surname = parts[-1]
                for variant in (surname.upper(), surname.lower(), surname):
                    if variant and variant not in candidates:
                        candidates.append(variant)

    return candidates


@dataclass(frozen=True)
class PdfUnlockResult:
    is_encrypted: bool
    unlock_status: str  # NOT_ENCRYPTED | UNLOCKED_IN_MEMORY | PASSWORD_REQUIRED
    unlocked_pdf_bytes: bytes | None


def unlock_pdf_in_memory(
    pdf_bytes: bytes,
    candidates: list[str] | None = None,
) -> PdfUnlockResult:
    """Unlock encrypted PDF strictly in memory (io.BytesIO); never writes decrypted PDF to disk."""
    import pikepdf

    try:
        with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
            was_encrypted = bool(pdf.is_encrypted)
            if not was_encrypted:
                return PdfUnlockResult(
                    is_encrypted=False,
                    unlock_status="NOT_ENCRYPTED",
                    unlocked_pdf_bytes=pdf_bytes,
                )
            buf = io.BytesIO()
            pdf.save(buf)
            return PdfUnlockResult(
                is_encrypted=True,
                unlock_status="UNLOCKED_IN_MEMORY",
                unlocked_pdf_bytes=buf.getvalue(),
            )
    except pikepdf.PasswordError:
        pass

    for pw in candidates or []:
        try:
            with pikepdf.open(io.BytesIO(pdf_bytes), password=pw) as pdf:
                buf = io.BytesIO()
                pdf.save(buf)
                return PdfUnlockResult(
                    is_encrypted=True,
                    unlock_status="UNLOCKED_IN_MEMORY",
                    unlocked_pdf_bytes=buf.getvalue(),
                )
        except pikepdf.PasswordError:
            continue

    return PdfUnlockResult(
        is_encrypted=True,
        unlock_status="PASSWORD_REQUIRED",
        unlocked_pdf_bytes=None,
    )


@dataclass
class PdfExtractionResult:
    page_count: int
    pages_text: list[str]
    full_text: str
    tables: list[list[list[str | None]]] = field(default_factory=list)
    chars_per_page: float = 0.0
    garbled_ratio: float = 0.0
    needs_ocr: bool = False


def extract_pdf_native(
    pdf_bytes: bytes,
    *,
    max_pages: int | None = None,
    ocr_min_chars_per_page: int = 50,
    table_settings: dict[str, Any] | None = None,
) -> PdfExtractionResult:
    """Extract layout-preserved text and tables from PDF bytes via pdfplumber (MIT)."""
    import pdfplumber

    pages_text: list[str] = []
    tables: list[list[list[str | None]]] = []

    t_settings = table_settings or {
        "vertical_strategy": "text",
        "horizontal_strategy": "text",
        "snap_tolerance": 3,
    }

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        total_pages = len(pdf.pages)
        scan_pages = pdf.pages if max_pages is None else pdf.pages[:max_pages]
        for page in scan_pages:
            raw_txt = page.extract_text(layout=True) or ""
            if not raw_txt.strip():
                raw_txt = page.extract_text() or ""
            norm_txt = normalize_nbsp(raw_txt)
            pages_text.append(norm_txt)
            extracted_tables = page.extract_tables(table_settings=t_settings) or []
            for tbl in extracted_tables:
                cleaned_tbl = [
                    [normalize_nbsp(cell).strip() if cell is not None else None for cell in row]
                    for row in tbl
                ]
                tables.append(cleaned_tbl)

    full_text = "\n\n".join(p for p in pages_text if p.strip())
    denom = max(len(pages_text), 1)
    chars_per_page = len(full_text.strip()) / denom

    garbled_hits = len(_GARBLED_CID_RE.findall(full_text))
    total_chars = max(len(full_text), 1)
    non_printable = sum(1 for ch in full_text if ord(ch) < 32 and ch not in "\n\r\t")
    garbled_ratio = (garbled_hits * 5 + non_printable) / total_chars

    needs_ocr = chars_per_page < ocr_min_chars_per_page or garbled_ratio > 0.15
    return PdfExtractionResult(
        page_count=total_pages,
        pages_text=pages_text,
        full_text=full_text,
        tables=tables,
        chars_per_page=chars_per_page,
        garbled_ratio=garbled_ratio,
        needs_ocr=needs_ocr,
    )
