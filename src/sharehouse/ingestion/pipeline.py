"""End-to-end IngestionService orchestrating Stage 1 -> Stage 2 -> Stage 3 -> Stage 4."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.ingestion.anti_spoof import build_bank_alert_event
from sharehouse.ingestion.cloudflare_email import poll_r2_kv_queue
from sharehouse.ingestion.gmail_api import exchange_or_refresh_gmail_token, sync_gmail_history
from sharehouse.ingestion.imap_client import ImapClientSession, sync_imap_mailbox
from sharehouse.ingestion.llm_adapter import extract_with_cloud_llm, extract_with_local_llm
from sharehouse.ingestion.ms_graph import refresh_ms_graph_access_token, sync_ms_graph_delta
from sharehouse.ingestion.ocr_worker import run_serialized_ocr
from sharehouse.ingestion.pdf_extractor import (
    extract_pdf_native,
    gather_pdf_password_candidates,
    normalize_nbsp,
    unlock_pdf_in_memory,
    unwrap_email_message,
)
from sharehouse.ingestion.pii_gateway import PiiRedactionAbortError
from sharehouse.ingestion.qr_decoder import decode_payment_qr_async
from sharehouse.ingestion.retention import compute_retention_expires_at
from sharehouse.ingestion.triage import (
    classify_email_message,
    compute_bytes_sha256,
    compute_message_dedup_key,
    detect_magic_mime,
    extract_domain,
    is_allowed_attachment_mime,
    load_known_sender_allowlists,
)
from sharehouse.ingestion.validator import Stage4ValidationResult, validate_and_score_bill
from sharehouse.ingestion.vendor_templates import VendorTemplateRegistry
from sharehouse.security.vault import VaultLockedError, VaultNotFoundError

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get_house_settings_row(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return cast(
        sqlite3.Row | None,
        conn.execute("SELECT * FROM house_settings WHERE house_id = 'default';").fetchone(),
    )


def _match_bank_account_for_alert(
    conn: sqlite3.Connection,
    *,
    sender_domain: str | None,
    body_text: str,
) -> sqlite3.Row | None:
    """Match an active bank_accounts row by institution/account hint from bank alert email."""
    rows = conn.execute(
        """
        SELECT ba.id, ba.account_mode, ba.currency, ba.display_name,
               ba.account_number_masked, ba.bsb, ba.payid_value,
               bc.institution_name
        FROM bank_accounts ba
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE ba.is_active = 1;
        """
    ).fetchall()
    if not rows:
        return None

    bank_cue = ""
    if sender_domain:
        sd = sender_domain.lower()
        for slug in ("westpac", "nab", "stgeorge"):
            if slug in sd:
                bank_cue = slug
                break

    best_row: sqlite3.Row | None = None
    best_score = -1
    lowered_body = body_text.lower()
    for r in rows:
        score = 0
        inst = str(r["institution_name"] or "").lower()
        disp = str(r["display_name"] or "").lower()
        if bank_cue and (
            bank_cue in inst or bank_cue in disp or (bank_cue == "stgeorge" and "st.george" in inst)
        ):
            score += 2
        masked = str(r["account_number_masked"] or "").strip()
        if masked:
            tail = masked[-4:]
            if len(tail) >= 3 and tail in body_text:
                score += 4
        if r["payid_value"] and str(r["payid_value"]).lower() in lowered_body:
            score += 4
        if r["bsb"] and str(r["bsb"]) in body_text:
            score += 3
        if score > best_score:
            best_score = score
            best_row = cast(sqlite3.Row, r)

    if best_score > 0:
        return best_row
    if len(rows) == 1:
        return cast(sqlite3.Row, rows[0])
    return None


def _match_vendor_row(
    conn: sqlite3.Connection,
    *,
    vendor_name: str | None = None,
    from_domain: str | None = None,
    bpay_biller_code: str | None = None,
) -> sqlite3.Row | None:
    if bpay_biller_code:
        row = cast(
            sqlite3.Row | None,
            conn.execute(
                "SELECT * FROM vendor_profiles WHERE bpay_biller_code = ? AND is_active = 1 LIMIT 1;",
                (bpay_biller_code,),
            ).fetchone(),
        )
        if row is not None:
            return row
    rows = conn.execute("SELECT * FROM vendor_profiles WHERE is_active = 1;").fetchall()
    for row in rows:
        if vendor_name and str(row["vendor_name"]).strip().lower() == vendor_name.strip().lower():
            return cast(sqlite3.Row, row)
        if from_domain:
            try:
                domains = json.loads(row["sender_domains_json"] or "[]")
            except ValueError:
                domains = []
            if any(
                from_domain.lower() == str(d).lower()
                or from_domain.lower().endswith(f".{str(d).lower()}")
                for d in domains
            ):
                return cast(sqlite3.Row, row)
    return None


def _build_bill_detail_dict(conn: sqlite3.Connection, bill_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM bills WHERE id = ?;", (bill_id,)).fetchone()
    if row is None:
        raise ValueError(f"Bill {bill_id!r} not found")

    att_row = None
    if row["primary_attachment_id"]:
        att_row = conn.execute(
            "SELECT is_encrypted_pdf, unlock_status FROM bill_attachments WHERE id = ?;",
            (row["primary_attachment_id"],),
        ).fetchone()

    pdf_pw_required = bool(att_row and str(att_row["unlock_status"]) == "PASSWORD_REQUIRED")
    anomalies = json.loads(row["anomalies_json"] or "[]")
    extracted = json.loads(row["extracted_payload_json"] or "{}")

    shares_rows = conn.execute(
        "SELECT * FROM bill_splits WHERE bill_id = ?;", (bill_id,)
    ).fetchall()
    shares = [
        {
            "target_type": str(s["target_type"]),
            "resident_id": s["resident_id"],
            "occupied_days": int(s["occupied_days"]),
            "total_period_days": int(s["total_period_days"]),
            "share_cents": int(s["share_cents"]),
            "paid_cents": int(s["paid_cents"]),
            "status": str(s["status"]),
        }
        for s in shares_rows
    ]
    overdue = max(0, int(row["previous_balance_cents"]) - int(row["payments_received_cents"]))
    return {
        "id": str(row["id"]),
        "status": str(row["status"]),
        "vendor_id": row["vendor_id"],
        "recurring_schedule_id": row["recurring_schedule_id"],
        "supersedes_bill_id": row["supersedes_bill_id"],
        "personal_excluded_cents": int(row["personal_excluded_cents"]),
        "splittable_principal_cents": int(row["splittable_principal_cents"]),
        "overdue_carryover_cents": overdue,
        "base_currency": str(row["base_currency"]),
        "fx_numerator": int(row["fx_numerator"]),
        "fx_denominator": int(row["fx_denominator"]),
        "fx_rate_micros": int(row["fx_rate_micros"]) if row["fx_rate_micros"] is not None else None,
        "fx_source": row["fx_source"],
        "base_splittable_principal_cents": row["base_splittable_principal_cents"],
        "fx_fee_cents": int(row["fx_fee_cents"]),
        "pdf_password_required": pdf_pw_required,
        "anomalies": anomalies,
        "extracted": extracted,
        "shares": shares,
        "comments": [],
    }


class IngestionService:
    """Implements IngestionServiceProtocol for Stage 1-4 email & document ingestion."""

    def __init__(self, registry: ServiceRegistry, options: RuntimeOptions) -> None:
        self.registry = registry
        self.options = options
        self.templates = VendorTemplateRegistry.load_from_paths(options.vendor_templates_dir)

    async def _emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.registry.event_bus is not None:
            try:
                await self.registry.event_bus.emit_ha_event(event_type, payload)
            except Exception:
                logger.exception("Failed to emit HA event %s", event_type)

    def _store_attachment_file(
        self,
        conn: sqlite3.Connection,
        *,
        raw_bytes: bytes,
        filename: str,
        detected_mime: str,
        ingested_email_id: str | None = None,
        uploaded_by_resident_id: str | None = None,
        is_encrypted_pdf: bool = False,
        unlock_status: str = "NOT_ENCRYPTED",
    ) -> tuple[str, bool]:
        """Store attachment under /data/attachments/ if retention != 0d; returns (id, is_dup)."""
        sha = compute_bytes_sha256(raw_bytes)
        existing = conn.execute(
            "SELECT id, storage_rel_path FROM bill_attachments WHERE content_sha256 = ? LIMIT 1;",
            (sha,),
        ).fetchone()
        if existing is not None:
            return str(existing["id"]), True

        house = _get_house_settings_row(conn)
        retention = (
            str(house["raw_artifact_retention"])
            if house is not None
            else self.options.raw_artifact_retention
        )
        now_iso = _utc_now_iso()
        att_id = f"att_{uuid.uuid4().hex}"
        ext = Path(filename).suffix[:12] or ".bin"
        rel_path_str = f"{att_id}{ext}"
        rel_path: str | None = None

        # Always keep file if PASSWORD_REQUIRED (ephemeral HITL staging) or retention != 0d
        if retention != "0d" or unlock_status == "PASSWORD_REQUIRED":
            att_dir = self.options.resolved_attachments_dir
            att_dir.mkdir(parents=True, exist_ok=True)
            dest = (att_dir / rel_path_str).resolve()
            dest.write_bytes(raw_bytes)
            rel_path = rel_path_str

        exp_at = compute_retention_expires_at(retention)
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO bill_attachments (
                    id, ingested_email_id, uploaded_by_resident_id, filename,
                    detected_mime_type, byte_size, content_sha256, storage_rel_path,
                    is_encrypted_pdf, unlock_status, retention_expires_at, purged_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?);
                """,
                (
                    att_id,
                    ingested_email_id,
                    uploaded_by_resident_id,
                    filename[:255],
                    detected_mime,
                    len(raw_bytes),
                    sha,
                    rel_path,
                    1 if is_encrypted_pdf else 0,
                    unlock_status,
                    exp_at,
                    now_iso,
                ),
            )
        return att_id, False

    async def _run_stage2_and_3(
        self,
        conn: sqlite3.Connection,
        *,
        raw_bytes: bytes,
        detected_mime: str,
        filename: str,
        from_domain: str | None = None,
        subject: str | None = None,
        extra_passwords: list[str] | None = None,
        vendor_id: str | None = None,
        category_hint: str | None = None,
        ocr_start_page: int = 0,
        ocr_max_pages: int | None = 3,
    ) -> dict[str, Any]:
        is_pdf = detected_mime == "application/pdf"
        is_encrypted = False
        unlock_status = "NOT_ENCRYPTED"
        working_bytes = raw_bytes

        if is_pdf:
            candidates = gather_pdf_password_candidates(
                conn, self.registry.vault, vendor_id=vendor_id, extra_passwords=extra_passwords
            )
            unlock_res = unlock_pdf_in_memory(raw_bytes, candidates)
            is_encrypted = unlock_res.is_encrypted
            unlock_status = unlock_res.unlock_status
            if unlock_status == "PASSWORD_REQUIRED":
                return {
                    "password_required": True,
                    "is_encrypted_pdf": True,
                    "unlock_status": "PASSWORD_REQUIRED",
                    "ocr_used": False,
                    "ocr_mean_confidence": None,
                    "extracted": self._build_password_required_draft(filename, category_hint),
                }
            assert unlock_res.unlocked_pdf_bytes is not None
            working_bytes = unlock_res.unlocked_pdf_bytes

        # Try QR deterministic first on PDFs and images (serialized under ocr_pdf_semaphore)
        qr_bill = await decode_payment_qr_async(
            working_bytes,
            is_pdf=is_pdf,
            semaphore=self.registry.ocr_pdf_semaphore,
        )
        if qr_bill is not None:
            return {
                "password_required": False,
                "is_encrypted_pdf": is_encrypted,
                "unlock_status": unlock_status,
                "ocr_used": False,
                "ocr_mean_confidence": None,
                "extracted": qr_bill,
            }

        extracted_text = ""
        tables: list[list[list[str | None]]] = []
        ocr_used = False
        ocr_mean_conf: float | None = None

        if is_pdf:
            native = extract_pdf_native(working_bytes)
            extracted_text = native.full_text
            tables = native.tables
            if native.needs_ocr:
                ocr_res = await run_serialized_ocr(
                    working_bytes,
                    is_pdf=True,
                    semaphore=self.registry.ocr_pdf_semaphore,
                    options=self.options,
                    start_page=ocr_start_page,
                    max_pages=ocr_max_pages,
                )
                ocr_used = True
                ocr_mean_conf = ocr_res.mean_confidence
                if ocr_res.text.strip():
                    extracted_text = ocr_res.text
        else:
            ocr_res = await run_serialized_ocr(
                working_bytes,
                is_pdf=False,
                semaphore=self.registry.ocr_pdf_semaphore,
                options=self.options,
                start_page=0,
                max_pages=1,
            )
            ocr_used = True
            ocr_mean_conf = ocr_res.mean_confidence
            extracted_text = ocr_res.text

        extracted_text = normalize_nbsp(extracted_text)

        # Stage 3A: Compiled YAML Vendor Templates
        tmpl_bill = self.templates.extract(
            extracted_text,
            tables=tables,
            from_domain=from_domain,
            subject=subject,
            filename=filename,
        )
        if tmpl_bill is not None:
            if ocr_used and isinstance(tmpl_bill.get("source_metadata"), dict):
                tmpl_bill["source_metadata"]["ocr_engine"] = self.options.effective_ocr_engine()
            return {
                "password_required": False,
                "is_encrypted_pdf": is_encrypted,
                "unlock_status": unlock_status,
                "ocr_used": ocr_used,
                "ocr_mean_confidence": ocr_mean_conf,
                "extracted": tmpl_bill,
                "raw_text": extracted_text,
            }

        # Stage 3B: Optional LAN Ollama / llama.cpp (configured via extra['local_llm_endpoint'])
        local_llm_cfg = self.registry.extra.get("local_llm_config")
        if isinstance(local_llm_cfg, dict) and local_llm_cfg.get("endpoint_url"):
            local_bill = await extract_with_local_llm(
                extracted_text,
                endpoint_url=str(local_llm_cfg["endpoint_url"]),
                model=str(local_llm_cfg.get("model", "qwen2.5:7b-instruct")),
            )
            if local_bill is not None:
                return {
                    "password_required": False,
                    "is_encrypted_pdf": is_encrypted,
                    "unlock_status": unlock_status,
                    "ocr_used": ocr_used,
                    "ocr_mean_confidence": ocr_mean_conf,
                    "extracted": local_bill,
                    "raw_text": extracted_text,
                }

        # Stage 3C: Optional Opt-in Cloud LLM (strictly behind Fail-Closed PII Gateway)
        cloud_llm_cfg = self.registry.extra.get("cloud_llm_config")
        if isinstance(cloud_llm_cfg, dict) and cloud_llm_cfg.get("api_key"):
            try:
                cloud_bill = await extract_with_cloud_llm(
                    extracted_text,
                    conn=conn,
                    provider=str(cloud_llm_cfg.get("provider", "openai")),
                    model=str(cloud_llm_cfg.get("model", "gpt-4o-mini")),
                    api_key=str(cloud_llm_cfg["api_key"]),
                    endpoint_url=cloud_llm_cfg.get("endpoint_url"),
                    audit=self.registry.audit,
                )
                if cloud_bill is not None:
                    return {
                        "password_required": False,
                        "is_encrypted_pdf": is_encrypted,
                        "unlock_status": unlock_status,
                        "ocr_used": ocr_used,
                        "ocr_mean_confidence": ocr_mean_conf,
                        "extracted": cloud_bill,
                        "raw_text": extracted_text,
                    }
            except PiiRedactionAbortError as exc:
                logger.warning("Stage 3C Cloud LLM aborted fail-closed: %s", exc.matched_rule_type)

        # Fallback manual/unparsed HITL draft
        return {
            "password_required": False,
            "is_encrypted_pdf": is_encrypted,
            "unlock_status": unlock_status,
            "ocr_used": ocr_used,
            "ocr_mean_confidence": ocr_mean_conf,
            "extracted": self._build_fallback_draft(filename, category_hint, extracted_text),
            "raw_text": extracted_text,
        }

    def _build_password_required_draft(
        self, filename: str, category_hint: str | None
    ) -> dict[str, Any]:
        today = date.today().isoformat()
        return {
            "schema_version": "1.0.0",
            "vendor_name": Path(filename).stem[:200] or "Encrypted PDF Bill",
            "category": category_hint or "other",
            "currency": self.options.default_currency,
            "issue_date": today,
            "due_date": None,
            "period_start": None,
            "period_end": None,
            "new_charges_cents": 0,
            "previous_balance_cents": 0,
            "payments_received_cents": 0,
            "adjustments_credits_cents": 0,
            "tax_cents": 0,
            "total_amount_due_cents": 0,
            "meter_read_type": "not_applicable",
            "payment_method": "manual",
            "extraction_tier": "manual",
            "confidence_score": 0.0,
            "validation_status": "FAIL",
            "payment_refs": {},
            "notes": f"Password Required for {filename}",
        }

    def _build_fallback_draft(
        self, filename: str, category_hint: str | None, text: str
    ) -> dict[str, Any]:
        today = date.today().isoformat()
        return {
            "schema_version": "1.0.0",
            "vendor_name": Path(filename).stem[:200] or "Unknown Vendor",
            "category": category_hint or "other",
            "currency": self.options.default_currency,
            "issue_date": today,
            "due_date": None,
            "period_start": None,
            "period_end": None,
            "new_charges_cents": 0,
            "previous_balance_cents": 0,
            "payments_received_cents": 0,
            "adjustments_credits_cents": 0,
            "tax_cents": 0,
            "total_amount_due_cents": 0,
            "meter_read_type": "not_applicable",
            "payment_method": "manual",
            "extraction_tier": "manual",
            "confidence_score": 0.25 if text.strip() else 0.0,
            "validation_status": "FAIL",
            "payment_refs": {},
            "notes": "Unmatched template; manual review required",
        }

    def _persist_bill(
        self,
        conn: sqlite3.Connection,
        *,
        val_res: Stage4ValidationResult,
        vendor_row: sqlite3.Row | None,
        ingested_email_id: str | None,
        attachment_id: str | None,
        actor_resident_id: str | None,
        notes: str | None = None,
        existing_bill_id: str | None = None,
    ) -> str:
        house = _get_house_settings_row(conn)
        base_currency = str(house["default_currency"]) if house else self.options.default_currency
        default_split = str(house["default_split_strategy"]) if house else "equal"
        vacancy_policy = str(house["vacancy_policy"]) if house else "absorb_by_active"
        now_iso = _utc_now_iso()

        b = val_res.bill
        pr = b.payment_refs
        ui = b.utility_identifiers
        bill_id = existing_bill_id or f"bill_{uuid.uuid4().hex}"

        payload_dict = b.model_dump(mode="json")
        anomalies_json = json.dumps(val_res.anomalies)
        payload_json = json.dumps(payload_dict)

        vendor_id = str(vendor_row["id"]) if vendor_row is not None else None
        paid_by = (
            str(vendor_row["default_paid_by_resident_id"])
            if (vendor_row and vendor_row["default_paid_by_resident_id"])
            else None
        )
        can_auto_post = val_res.auto_approved and self.registry.ledger is not None
        # Always insert initial draft/pending row as NEEDS_REVIEW (or PAID_ZERO when non-auto-post 0-bill);
        # LedgerService.post_bill_approval() atomically creates splits + journal entry and seals APPROVED.
        initial_status = "NEEDS_REVIEW" if val_res.auto_approved else val_res.bill_status

        with begin_immediate(conn):
            if existing_bill_id is None:
                conn.execute(
                    """
                    INSERT INTO bills (
                        id, house_id, vendor_id, ingested_email_id, primary_attachment_id,
                        supersedes_bill_id, supersedes_invoice_number, schema_version,
                        vendor_name, category, currency, base_currency,
                        fx_numerator, fx_denominator, fx_source, fx_fee_cents,
                        issue_date, due_date, period_start, period_end,
                        new_charges_cents, previous_balance_cents, payments_received_cents,
                        adjustments_credits_cents, personal_excluded_cents, tax_cents,
                        total_amount_due_cents, tax_rate_bps, is_credit_note,
                        meter_read_type, payment_method, paid_by_resident_id,
                        extraction_tier, confidence_score, validation_status, status,
                        split_strategy, vacancy_policy_applied,
                        bpay_biller_code, bpay_crn, bpay_crn_type, bsb, account_number,
                        payid_type, payid_value, iban, epc_qr_ref, qrr_ref,
                        nmi, mirn_dpi, account_ref, invoice_number,
                        usage_quantity, usage_unit,
                        anomalies_json, field_confidences_json, source_metadata_json,
                        extracted_payload_json, notes,
                        approved_by_resident_id, approved_at, auto_approved,
                        created_at, updated_at
                    ) VALUES (
                        ?, 'default', ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?, ?,
                        1, 1, 'same_currency', 0,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, 0, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?,
                        ?, ?, ?,
                        ?, ?,
                        ?, ?, ?,
                        ?, ?
                    );
                    """,
                    (
                        bill_id,
                        vendor_id,
                        ingested_email_id,
                        attachment_id,
                        val_res.supersedes_bill_id,
                        b.supersedes_invoice_number,
                        b.schema_version,
                        b.vendor_name,
                        b.category,
                        b.currency,
                        base_currency,
                        b.issue_date,
                        b.due_date,
                        b.period_start,
                        b.period_end,
                        b.new_charges_cents,
                        b.previous_balance_cents,
                        b.payments_received_cents,
                        b.adjustments_credits_cents,
                        b.tax_cents,
                        b.total_amount_due_cents,
                        b.tax_rate_bps,
                        1 if b.is_credit_note else 0,
                        b.meter_read_type,
                        b.payment_method,
                        paid_by,
                        b.extraction_tier,
                        val_res.confidence_score,
                        val_res.validation_status,
                        initial_status,
                        default_split,
                        vacancy_policy,
                        pr.bpay_biller_code,
                        pr.bpay_crn,
                        pr.bpay_crn_type,
                        pr.bsb,
                        pr.account_number,
                        pr.payid_type,
                        pr.payid_value,
                        pr.iban,
                        pr.epc_qr_ref,
                        pr.qrr_ref,
                        ui.nmi if ui else None,
                        ui.mirn_dpi if ui else None,
                        ui.account_ref if ui else None,
                        ui.invoice_number if ui else None,
                        b.usage.quantity if b.usage else None,
                        b.usage.unit if b.usage else None,
                        anomalies_json,
                        json.dumps(b.field_confidences) if b.field_confidences else None,
                        json.dumps(b.source_metadata.model_dump(mode="json"))
                        if b.source_metadata
                        else None,
                        payload_json,
                        notes or b.notes,
                        None,
                        None,
                        1 if can_auto_post else 0,
                        now_iso,
                        now_iso,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE bills
                       SET vendor_id = ?, supersedes_bill_id = ?,
                           vendor_name = ?, category = ?, currency = ?,
                           issue_date = ?, due_date = ?, period_start = ?, period_end = ?,
                           new_charges_cents = ?, previous_balance_cents = ?, payments_received_cents = ?,
                           adjustments_credits_cents = ?, tax_cents = ?, total_amount_due_cents = ?,
                           is_credit_note = ?, meter_read_type = ?, payment_method = ?,
                           extraction_tier = ?, confidence_score = ?, validation_status = ?, status = ?,
                           bpay_biller_code = ?, bpay_crn = ?, bpay_crn_type = ?, bsb = ?, account_number = ?,
                           payid_type = ?, payid_value = ?, iban = ?, epc_qr_ref = ?, qrr_ref = ?,
                           nmi = ?, mirn_dpi = ?, account_ref = ?, invoice_number = ?,
                           usage_quantity = ?, usage_unit = ?,
                           anomalies_json = ?, extracted_payload_json = ?, updated_at = ?
                     WHERE id = ?;
                    """,
                    (
                        vendor_id,
                        val_res.supersedes_bill_id,
                        b.vendor_name,
                        b.category,
                        b.currency,
                        b.issue_date,
                        b.due_date,
                        b.period_start,
                        b.period_end,
                        b.new_charges_cents,
                        b.previous_balance_cents,
                        b.payments_received_cents,
                        b.adjustments_credits_cents,
                        b.tax_cents,
                        b.total_amount_due_cents,
                        1 if b.is_credit_note else 0,
                        b.meter_read_type,
                        b.payment_method,
                        b.extraction_tier,
                        val_res.confidence_score,
                        val_res.validation_status,
                        initial_status,
                        pr.bpay_biller_code,
                        pr.bpay_crn,
                        pr.bpay_crn_type,
                        pr.bsb,
                        pr.account_number,
                        pr.payid_type,
                        pr.payid_value,
                        pr.iban,
                        pr.epc_qr_ref,
                        pr.qrr_ref,
                        ui.nmi if ui else None,
                        ui.mirn_dpi if ui else None,
                        ui.account_ref if ui else None,
                        ui.invoice_number if ui else None,
                        b.usage.quantity if b.usage else None,
                        b.usage.unit if b.usage else None,
                        anomalies_json,
                        payload_json,
                        now_iso,
                        existing_bill_id,
                    ),
                )
                conn.execute("DELETE FROM bill_line_items WHERE bill_id = ?;", (bill_id,))

            if b.line_items:
                for idx, item in enumerate(b.line_items):
                    conn.execute(
                        """
                        INSERT INTO bill_line_items (
                            bill_id, line_order, description, charge_type,
                            quantity, unit, amount_cents, gst_applicable,
                            allocation_mode, assigned_resident_ids_json, split_rule_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            bill_id,
                            idx,
                            item.description,
                            item.charge_type,
                            item.quantity,
                            item.unit,
                            item.amount_cents,
                            None
                            if item.gst_applicable is None
                            else (1 if item.gst_applicable else 0),
                            item.allocation_mode or "house_split",
                            json.dumps(item.assigned_resident_ids or []),
                            json.dumps(item.split_rule or {"strategy": "equal"}),
                        ),
                    )

        # If auto-approved and ledger service is registered, post double-entry ledger atomically
        if can_auto_post and self.registry.ledger is not None:
            try:
                self.registry.ledger.post_bill_approval(
                    conn, bill_id, actor_resident_id or "system_auto_approve", "system_scheduler"
                )
            except Exception:
                logger.exception(
                    "Auto-approve ledger post failed for %s; keeping NEEDS_REVIEW", bill_id
                )
                with begin_immediate(conn):
                    conn.execute(
                        "UPDATE bills SET auto_approved = 0 WHERE id = ? AND status = 'NEEDS_REVIEW';",
                        (bill_id,),
                    )
                val_res.auto_approved = False
                val_res.bill_status = "NEEDS_REVIEW"
        elif val_res.auto_approved:
            val_res.auto_approved = False
            val_res.bill_status = "NEEDS_REVIEW"

        return bill_id

    async def _emit_bill_events(self, bill_id: str, val_res: Stage4ValidationResult) -> None:
        b = val_res.bill
        await self._emit_event(
            "sharehouse_bill_received",
            {
                "bill_id": bill_id,
                "vendor_name": b.vendor_name,
                "category": b.category,
                "new_charges_cents": b.new_charges_cents,
                "total_amount_due_cents": b.total_amount_due_cents,
                "currency": b.currency,
                "due_date": b.due_date,
                "extraction_tier": b.extraction_tier,
                "confidence_score": val_res.confidence_score,
            },
        )
        if val_res.arrears_alert_payload is not None:
            payload = dict(val_res.arrears_alert_payload)
            payload["bill_id"] = bill_id
            await self._emit_event("sharehouse_arrears_detected", payload)

        if val_res.auto_approved:
            await self._emit_event(
                "sharehouse_bill_approved",
                {
                    "bill_id": bill_id,
                    "vendor_name": b.vendor_name,
                    "category": b.category,
                    "splittable_principal_cents": val_res.splittable_principal_cents,
                    "due_date": b.due_date,
                    "approved_by_user_id": "auto_approve",
                    "auto_approved": True,
                },
            )
        elif val_res.bill_status == "NEEDS_REVIEW":
            await self._emit_event(
                "sharehouse_bill_needs_review",
                {
                    "bill_id": bill_id,
                    "vendor_name": b.vendor_name,
                    "reason_codes": [a["code"] for a in val_res.anomalies],
                    "validation_status": val_res.validation_status,
                    "confidence_score": val_res.confidence_score,
                    "due_date": b.due_date,
                },
            )

    async def ingest_uploaded_bill(
        self,
        conn: sqlite3.Connection,
        raw_bytes: bytes,
        filename: str,
        content_type: str,
        actor_resident_id: str,
        category: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        detected = detect_magic_mime(raw_bytes)
        if not is_allowed_attachment_mime(detected):
            # Allow .eml upload via manual endpoint
            if filename.lower().endswith(".eml") or content_type == "message/rfc822":
                email_res = await self.ingest_raw_email(
                    conn, None, "MANUAL_UPLOAD", 0, 0, raw_bytes
                )
                if email_res.get("bill_id"):
                    detail = _build_bill_detail_dict(conn, str(email_res["bill_id"]))
                    is_dup = bool(email_res.get("duplicate"))
                    detail["duplicate"] = is_dup
                    detail["_duplicate"] = is_dup
                    return detail
                raise ValueError("Uploaded EML did not produce a bill")
            raise ValueError(f"Unsupported file magic type for {filename!r}")

        assert detected is not None
        sha = compute_bytes_sha256(raw_bytes)
        existing_bill = conn.execute(
            """
            SELECT b.id FROM bills b
            JOIN bill_attachments ba ON ba.id = b.primary_attachment_id
            WHERE ba.content_sha256 = ?
            LIMIT 1;
            """,
            (sha,),
        ).fetchone()
        if existing_bill is not None:
            detail = _build_bill_detail_dict(conn, str(existing_bill["id"]))
            detail["duplicate"] = True
            detail["_duplicate"] = True
            return detail

        stage_out = await self._run_stage2_and_3(
            conn,
            raw_bytes=raw_bytes,
            detected_mime=detected,
            filename=filename,
            category_hint=category,
        )
        extracted = stage_out["extracted"]
        if category:
            extracted["category"] = category
        if notes is not None:
            extracted["notes"] = notes

        att_id, _ = self._store_attachment_file(
            conn,
            raw_bytes=raw_bytes,
            filename=filename,
            detected_mime=detected,
            uploaded_by_resident_id=actor_resident_id,
            is_encrypted_pdf=bool(stage_out["is_encrypted_pdf"]),
            unlock_status=str(stage_out["unlock_status"]),
        )

        vendor_row = _match_vendor_row(
            conn,
            vendor_name=extracted.get("vendor_name"),
            bpay_biller_code=(extracted.get("payment_refs") or {}).get("bpay_biller_code"),
        )
        house = _get_house_settings_row(conn)
        house_curr = str(house["default_currency"]) if house else self.options.default_currency

        if stage_out["password_required"]:
            val_res = Stage4ValidationResult(
                bill=validate_and_score_bill(
                    conn, extracted, vendor_row=vendor_row, house_currency=house_curr
                ).bill,
                validation_status="FAIL",
                bill_status="NEEDS_REVIEW",
                confidence_score=0.0,
                anomalies=[],
            )
        else:
            val_res = validate_and_score_bill(
                conn,
                extracted,
                vendor_row=vendor_row,
                house_currency=house_curr,
                ocr_used=bool(stage_out["ocr_used"]),
                ocr_mean_confidence=stage_out["ocr_mean_confidence"],
            )
            if val_res.is_semantic_duplicate and val_res.duplicate_bill_id:
                detail = _build_bill_detail_dict(conn, val_res.duplicate_bill_id)
                detail["duplicate"] = True
                detail["_duplicate"] = True
                return detail

        bill_id = self._persist_bill(
            conn,
            val_res=val_res,
            vendor_row=vendor_row,
            ingested_email_id=None,
            attachment_id=att_id,
            actor_resident_id=actor_resident_id,
            notes=notes,
        )
        await self._emit_bill_events(bill_id, val_res)
        detail = _build_bill_detail_dict(conn, bill_id)
        detail["duplicate"] = False
        detail["_duplicate"] = False
        return detail

    async def unlock_bill_pdf(
        self,
        conn: sqlite3.Connection,
        bill_id: str,
        password: str,
        save_to_vault: bool,
        actor_resident_id: str,
    ) -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT b.id, b.vendor_id, b.primary_attachment_id,
                   ba.filename, ba.detected_mime_type, ba.storage_rel_path
            FROM bills b
            JOIN bill_attachments ba ON ba.id = b.primary_attachment_id
            WHERE b.id = ?;
            """,
            (bill_id,),
        ).fetchone()
        if row is None or not row["storage_rel_path"]:
            raise FileNotFoundError(f"Attachment for bill {bill_id!r} not found")

        pdf_path = self.options.resolved_attachments_dir / str(row["storage_rel_path"])
        raw_bytes = pdf_path.read_bytes()

        stage_out = await self._run_stage2_and_3(
            conn,
            raw_bytes=raw_bytes,
            detected_mime=str(row["detected_mime_type"]),
            filename=str(row["filename"]),
            extra_passwords=[password],
            vendor_id=row["vendor_id"],
        )
        if stage_out["password_required"]:
            raise ValueError("Provided PDF password failed to unlock attachment")

        if save_to_vault:
            secret_meta = self.registry.vault.create_secret(
                category="pdf_password",
                label=f"PDF Password ({bill_id})",
                plaintext_value=password,
            )
            if row["vendor_id"]:
                with begin_immediate(conn):
                    conn.execute(
                        "UPDATE vendor_profiles SET pdf_password_vault_secret_id = ? WHERE id = ?;",
                        (secret_meta.id, str(row["vendor_id"])),
                    )

        with begin_immediate(conn):
            conn.execute(
                "UPDATE bill_attachments SET unlock_status = 'UNLOCKED_IN_MEMORY' WHERE id = ?;",
                (str(row["primary_attachment_id"]),),
            )

        extracted = stage_out["extracted"]
        vendor_row = _match_vendor_row(
            conn,
            vendor_name=extracted.get("vendor_name"),
            bpay_biller_code=(extracted.get("payment_refs") or {}).get("bpay_biller_code"),
        )
        house = _get_house_settings_row(conn)
        house_curr = str(house["default_currency"]) if house else self.options.default_currency

        val_res = validate_and_score_bill(
            conn,
            extracted,
            vendor_row=vendor_row,
            house_currency=house_curr,
            ocr_used=bool(stage_out["ocr_used"]),
            ocr_mean_confidence=stage_out["ocr_mean_confidence"],
            bill_id_for_events=bill_id,
        )
        self._persist_bill(
            conn,
            val_res=val_res,
            vendor_row=vendor_row,
            ingested_email_id=None,
            attachment_id=str(row["primary_attachment_id"]),
            actor_resident_id=actor_resident_id,
            existing_bill_id=bill_id,
        )
        return _build_bill_detail_dict(conn, bill_id)

    async def ocr_remaining_pages(
        self,
        conn: sqlite3.Connection,
        bill_id: str,
        actor_resident_id: str,
    ) -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT b.id, b.vendor_id, b.primary_attachment_id, b.status,
                   ba.filename, ba.detected_mime_type, ba.storage_rel_path
            FROM bills b
            JOIN bill_attachments ba ON ba.id = b.primary_attachment_id
            WHERE b.id = ?;
            """,
            (bill_id,),
        ).fetchone()
        if row is None or not row["storage_rel_path"]:
            raise FileNotFoundError(f"Attachment for bill {bill_id!r} not found")

        pdf_path = self.options.resolved_attachments_dir / str(row["storage_rel_path"])
        raw_bytes = pdf_path.read_bytes()

        candidates = gather_pdf_password_candidates(
            conn, self.registry.vault, vendor_id=row["vendor_id"]
        )
        unlock_res = unlock_pdf_in_memory(raw_bytes, candidates)
        if unlock_res.unlock_status == "PASSWORD_REQUIRED" or unlock_res.unlocked_pdf_bytes is None:
            raise ValueError("PDF is password-locked; unlock before running OCR")

        ocr_res = await run_serialized_ocr(
            unlock_res.unlocked_pdf_bytes,
            is_pdf=True,
            semaphore=self.registry.ocr_pdf_semaphore,
            options=self.options,
            start_page=3,
            max_pages=None,
        )
        if ocr_res.text.strip() and row["status"] in {"DRAFT", "NEEDS_REVIEW"}:
            tmpl_bill = self.templates.extract(ocr_res.text, filename=str(row["filename"]))
            if tmpl_bill is not None:
                vendor_row = _match_vendor_row(
                    conn,
                    vendor_name=tmpl_bill.get("vendor_name"),
                    bpay_biller_code=(tmpl_bill.get("payment_refs") or {}).get("bpay_biller_code"),
                )
                house = _get_house_settings_row(conn)
                house_curr = (
                    str(house["default_currency"]) if house else self.options.default_currency
                )
                val_res = validate_and_score_bill(
                    conn,
                    tmpl_bill,
                    vendor_row=vendor_row,
                    house_currency=house_curr,
                    ocr_used=True,
                    ocr_mean_confidence=ocr_res.mean_confidence,
                    bill_id_for_events=bill_id,
                )
                self._persist_bill(
                    conn,
                    val_res=val_res,
                    vendor_row=vendor_row,
                    ingested_email_id=None,
                    attachment_id=str(row["primary_attachment_id"]),
                    actor_resident_id=actor_resident_id,
                    existing_bill_id=bill_id,
                )
        return _build_bill_detail_dict(conn, bill_id)

    async def ingest_raw_email(
        self,
        conn: sqlite3.Connection,
        email_account_id: str | None,
        mailbox: str,
        uidvalidity: int,
        uid: int,
        raw_mime: bytes,
    ) -> dict[str, Any]:
        msg, unwrapped = unwrap_email_message(raw_mime)
        message_id = str(msg.get("Message-ID") or "").strip() or None
        from_hdr = str(msg.get("From") or "")
        subject = str(msg.get("Subject") or "")

        dedup_hash = compute_message_dedup_key(
            mailbox,
            message_id,
            from_hdr=from_hdr,
            subject=subject,
            rfc822_size=len(raw_mime),
        )
        already_seen = False
        if email_account_id is not None:
            row = conn.execute(
                "SELECT 1 FROM ingested_emails WHERE email_account_id = ? AND message_dedup_hash = ? LIMIT 1;",
                (email_account_id, dedup_hash),
            ).fetchone()
            already_seen = row is not None

        # Validate attachments via magic bytes
        valid_attachments: list[tuple[str, str, bytes]] = []
        attachment_seen = False
        for fname, _ctype, data in unwrapped.attachments:
            if len(data) > self.options.max_upload_bytes:
                continue
            magic = detect_magic_mime(data)
            if is_allowed_attachment_mime(magic):
                assert magic is not None
                valid_attachments.append((fname, magic, data))
                sha = compute_bytes_sha256(data)
                if conn.execute(
                    "SELECT 1 FROM bill_attachments WHERE content_sha256 = ? LIMIT 1;", (sha,)
                ).fetchone():
                    attachment_seen = True

        vendor_domains, resident_emails = load_known_sender_allowlists(conn)
        decision = classify_email_message(
            msg,
            vendor_domains=vendor_domains,
            resident_emails=resident_emails,
            has_pdf_or_image_attachment=bool(valid_attachments),
            already_seen_dedup=already_seen,
            attachment_already_seen=attachment_seen,
        )

        now_iso = _utc_now_iso()
        ingested_id = f"eml_{uuid.uuid4().hex}"
        body_sha = compute_bytes_sha256(unwrapped.text_body.encode("utf-8"))

        if decision.triage_class in {"DUPLICATE_SKIP", "IGNORE_NON_BILL"}:
            # Persist watermark/header-only troubleshooting metadata without storing bodies or attachments
            if email_account_id is not None and not already_seen:
                with begin_immediate(conn):
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO ingested_emails (
                            id, email_account_id, mailbox, imap_uidvalidity, imap_uid,
                            message_dedup_hash, rfc5322_message_id, from_address, from_domain,
                            subject_redacted, received_at, triage_class, body_content_sha256, processed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?);
                        """,
                        (
                            ingested_id,
                            email_account_id,
                            mailbox,
                            uidvalidity,
                            uid,
                            dedup_hash,
                            message_id,
                            decision.from_address,
                            decision.from_domain,
                            None,
                            now_iso,
                            decision.triage_class,
                            now_iso,
                        ),
                    )
            return {
                "triage_class": decision.triage_class,
                "duplicate": decision.triage_class == "DUPLICATE_SKIP",
            }

        # BANK_TRANSACTION_ALERT -> Anti-Spoofing Gate -> Contract #3 BankTransactionEvent
        if decision.triage_class == "BANK_TRANSACTION_ALERT":
            acct_row = None
            if email_account_id is not None:
                acct_row = conn.execute(
                    "SELECT trusted_authserv_id FROM email_accounts WHERE id = ?;",
                    (email_account_id,),
                ).fetchone()
            trusted_authserv = (
                str(acct_row["trusted_authserv_id"])
                if (acct_row and acct_row["trusted_authserv_id"])
                else None
            )

            bank_acct = _match_bank_account_for_alert(
                conn,
                sender_domain=decision.from_domain,
                body_text=f"{unwrapped.subject}\n{unwrapped.text_body}",
            )
            bank_acct_id = str(bank_acct["id"]) if bank_acct else "acct_default"
            bank_acct_mode: Any = str(bank_acct["account_mode"]) if bank_acct else "MIXED_PERSONAL"
            bank_currency = (
                str(bank_acct["currency"]) if bank_acct else self.options.default_currency
            )

            tx_event, spoof_res = build_bank_alert_event(
                msg,
                unwrapped.text_body,
                account_id=bank_acct_id,
                account_mode=bank_acct_mode,
                trusted_authserv_id=trusted_authserv,
                currency=bank_currency,
            )
            house = _get_house_settings_row(conn)
            house_tz = str(house["timezone"]) if house else self.options.timezone
            persisted_bus_result: dict[str, Any] | None = None
            with begin_immediate(conn):
                conn.execute(
                    """
                    INSERT INTO ingested_emails (
                        id, email_account_id, mailbox, imap_uidvalidity, imap_uid,
                        message_dedup_hash, rfc5322_message_id, from_address, from_domain,
                        subject_redacted, received_at, triage_class, authserv_id,
                        spf_result, dkim_result, dmarc_result, dkim_domain,
                        body_content_sha256, processed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        ingested_id,
                        email_account_id,
                        mailbox,
                        uidvalidity,
                        uid,
                        dedup_hash,
                        message_id,
                        decision.from_address,
                        decision.from_domain,
                        unwrapped.subject[:120],
                        now_iso,
                        "BANK_TRANSACTION_ALERT",
                        spoof_res.authserv_id,
                        spoof_res.spf,
                        spoof_res.dkim,
                        spoof_res.dmarc,
                        spoof_res.dkim_domain,
                        body_sha,
                        now_iso,
                    ),
                )
                if tx_event is not None and bank_acct is not None:
                    try:
                        from sharehouse.banking.bus import ingest_bank_events

                        persisted_bus_result = ingest_bank_events(
                            conn,
                            [tx_event],
                            house_timezone=house_tz,
                            registry=self.registry,
                            audit=self.registry.audit,
                        )
                    except ModuleNotFoundError:
                        pass
            return {
                "triage_class": "BANK_TRANSACTION_ALERT",
                "ingested_email_id": ingested_id,
                "bank_alert_created": tx_event is not None,
                "anti_spoof_verified": spoof_res.verified,
                "anti_spoof_failure": spoof_res.failure_reason,
                "bank_event": tx_event.model_dump(mode="json") if tx_event else None,
                "bank_bus_result": persisted_bus_result,
            }

        # QUARANTINE_UNKNOWN_SENDER or UTILITY_BILL
        fwd_res_id: str | None = None
        if decision.forwarded_by_email:
            res_row = conn.execute(
                "SELECT id FROM residents WHERE lower(email) = ? LIMIT 1;",
                (decision.forwarded_by_email.lower(),),
            ).fetchone()
            if res_row:
                fwd_res_id = str(res_row["id"])

        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO ingested_emails (
                    id, email_account_id, mailbox, imap_uidvalidity, imap_uid,
                    message_dedup_hash, rfc5322_message_id, from_address, from_domain,
                    subject_redacted, received_at, forwarded_by_resident_id, triage_class,
                    body_content_sha256, processed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    ingested_id,
                    email_account_id,
                    mailbox,
                    uidvalidity,
                    uid,
                    dedup_hash,
                    message_id,
                    decision.from_address,
                    decision.from_domain,
                    unwrapped.subject[:120],
                    now_iso,
                    fwd_res_id,
                    decision.triage_class,
                    body_sha,
                    now_iso,
                ),
            )

        if decision.triage_class == "QUARANTINE_UNKNOWN_SENDER":
            return {"triage_class": "QUARANTINE_UNKNOWN_SENDER", "ingested_email_id": ingested_id}

        # UTILITY_BILL -> Stage 2 -> Stage 3 -> Stage 4
        orig_domain = extract_domain(unwrapped.original_from) or decision.from_domain
        if valid_attachments:
            fname, magic, data = valid_attachments[0]
            stage_out = await self._run_stage2_and_3(
                conn,
                raw_bytes=data,
                detected_mime=magic,
                filename=fname,
                from_domain=orig_domain,
                subject=unwrapped.subject,
                category_hint=decision.plus_category_hint,
            )
            att_id, _ = self._store_attachment_file(
                conn,
                raw_bytes=data,
                filename=fname,
                detected_mime=magic,
                ingested_email_id=ingested_id,
                is_encrypted_pdf=bool(stage_out["is_encrypted_pdf"]),
                unlock_status=str(stage_out["unlock_status"]),
            )
            extracted = stage_out["extracted"]
            ocr_used = bool(stage_out["ocr_used"])
            ocr_conf = stage_out["ocr_mean_confidence"]
            pw_req = bool(stage_out["password_required"])
        else:
            # HTML / plain-text bill without PDF attachment
            tmpl_bill = self.templates.extract(
                unwrapped.text_body,
                from_domain=orig_domain,
                subject=unwrapped.subject,
            )
            extracted = tmpl_bill or self._build_fallback_draft(
                "email_body.txt", decision.plus_category_hint, unwrapped.text_body
            )
            att_id = None
            ocr_used = False
            ocr_conf = None
            pw_req = False

        if (
            decision.plus_category_hint
            and decision.plus_category_hint != "bank_alert"
            and extracted.get("category") == "other"
        ):
            extracted["category"] = decision.plus_category_hint

        vendor_row = _match_vendor_row(
            conn,
            vendor_name=extracted.get("vendor_name"),
            from_domain=orig_domain,
            bpay_biller_code=(extracted.get("payment_refs") or {}).get("bpay_biller_code"),
        )
        house = _get_house_settings_row(conn)
        house_curr = str(house["default_currency"]) if house else self.options.default_currency

        if pw_req:
            val_res = Stage4ValidationResult(
                bill=validate_and_score_bill(
                    conn, extracted, vendor_row=vendor_row, house_currency=house_curr
                ).bill,
                validation_status="FAIL",
                bill_status="NEEDS_REVIEW",
                confidence_score=0.0,
                anomalies=[],
            )
        else:
            val_res = validate_and_score_bill(
                conn,
                extracted,
                vendor_row=vendor_row,
                house_currency=house_curr,
                ocr_used=ocr_used,
                ocr_mean_confidence=ocr_conf,
            )
            if val_res.is_semantic_duplicate and val_res.duplicate_bill_id:
                return {
                    "triage_class": "DUPLICATE_SKIP",
                    "duplicate": True,
                    "bill_id": val_res.duplicate_bill_id,
                }

        bill_id = self._persist_bill(
            conn,
            val_res=val_res,
            vendor_row=vendor_row,
            ingested_email_id=ingested_id,
            attachment_id=att_id,
            actor_resident_id=fwd_res_id,
        )
        await self._emit_bill_events(bill_id, val_res)
        return {
            "triage_class": "UTILITY_BILL",
            "ingested_email_id": ingested_id,
            "bill_created": True,
            "bill_id": bill_id,
        }

    async def sync_email_account(
        self,
        conn: sqlite3.Connection,
        account_id: str,
    ) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM email_accounts WHERE id = ?;", (account_id,)).fetchone()
        if row is None:
            raise LookupError(f"Email account {account_id!r} not found")

        channel = str(row["channel_type"])
        folders = json.loads(row["monitored_folders_json"] or '["INBOX"]')
        vault_id = str(row["vault_secret_id"]) if row["vault_secret_id"] else None
        secret_val = ""
        if vault_id:
            with contextlib.suppress(VaultNotFoundError, VaultLockedError):
                secret_val = self.registry.vault.get_secret_plaintext(vault_id)

        async def _cb(mb: str, uv: int, uid_val: int, raw: bytes) -> dict[str, Any]:
            return await self.ingest_raw_email(conn, account_id, mb, uv, uid_val, raw)

        total_fetched = 0
        total_bills = 0
        total_alerts = 0

        if channel == "imap_app_password":
            if not row["imap_host"] or not secret_val:
                return {
                    "account_id": account_id,
                    "queued": True,
                    "messages_fetched": 0,
                    "bills_created": 0,
                    "bank_alerts_created": 0,
                }
            client = ImapClientSession(
                str(row["imap_host"]),
                int(row["imap_port"] or 993),
                use_tls=bool(int(row["imap_use_tls"])),
            )
            await asyncio.to_thread(client.connect_and_login, str(row["email_address"]), secret_val)
            try:
                for mb in folders:
                    res = await sync_imap_mailbox(
                        conn,
                        email_account_id=account_id,
                        mailbox=str(mb),
                        client=client,
                        ingest_callback=_cb,
                        audit=self.registry.audit,
                    )
                    total_fetched += res["messages_fetched"]
                    total_bills += res["bills_created"]
                    total_alerts += res["bank_alerts_created"]
            finally:
                await asyncio.to_thread(client.close_logout)
        elif channel == "ms_graph_device_code":
            if not secret_val:
                return {
                    "account_id": account_id,
                    "queued": True,
                    "messages_fetched": 0,
                    "bills_created": 0,
                    "bank_alerts_created": 0,
                }
            access_token = secret_val
            client_id = str(
                row["imap_host"] or self.registry.extra.get("ms_graph_client_id") or ""
            ).strip()
            refresh_tok = secret_val
            if secret_val.lstrip().startswith("{"):
                with contextlib.suppress(ValueError):
                    parsed_sec = json.loads(secret_val)
                    if isinstance(parsed_sec, dict):
                        refresh_tok = str(parsed_sec.get("refresh_token") or secret_val)
                        client_id = str(parsed_sec.get("client_id") or client_id).strip()
            if client_id and refresh_tok:
                access_token = await refresh_ms_graph_access_token(
                    conn,
                    email_account_id=account_id,
                    client_id=client_id,
                    refresh_token=refresh_tok,
                    vault=self.registry.vault,
                    vault_secret_id=vault_id,
                )
            res = await sync_ms_graph_delta(
                conn,
                email_account_id=account_id,
                folder_id=str(folders[0] if folders else "Inbox"),
                access_token=access_token,
                ingest_raw_mime_fn=lambda mb, raw: self.ingest_raw_email(
                    conn, account_id, mb, 0, 0, raw
                ),
            )
            total_fetched += res["messages_fetched"]
            total_bills += res["bills_created"]
            total_alerts += res["bank_alerts_created"]
        elif channel == "byo_gcp_gmail":
            if not secret_val:
                return {
                    "account_id": account_id,
                    "queued": True,
                    "messages_fetched": 0,
                    "bills_created": 0,
                    "bank_alerts_created": 0,
                }
            gmail_access_token = secret_val
            gmail_cfg = self.registry.extra.get("gmail_oauth_client")
            g_cid = str(gmail_cfg.get("client_id", "")) if isinstance(gmail_cfg, dict) else ""
            g_csec = str(gmail_cfg.get("client_secret", "")) if isinstance(gmail_cfg, dict) else ""
            g_refresh = secret_val
            if secret_val.lstrip().startswith("{"):
                with contextlib.suppress(ValueError):
                    parsed_g = json.loads(secret_val)
                    if isinstance(parsed_g, dict):
                        g_refresh = str(parsed_g.get("refresh_token") or secret_val)
                        g_cid = str(parsed_g.get("client_id") or g_cid)
                        g_csec = str(parsed_g.get("client_secret") or g_csec)
            if g_cid and g_csec and g_refresh:
                tok_status = await exchange_or_refresh_gmail_token(
                    conn,
                    email_account_id=account_id,
                    client_id=g_cid,
                    client_secret=g_csec,
                    refresh_token=g_refresh,
                )
                gmail_access_token = tok_status.access_token
                if vault_id and tok_status.refresh_token and tok_status.refresh_token != g_refresh:
                    with contextlib.suppress(VaultNotFoundError, VaultLockedError):
                        self.registry.vault.rotate_secret(
                            vault_id,
                            plaintext_value=json.dumps(
                                {
                                    "client_id": g_cid,
                                    "client_secret": g_csec,
                                    "refresh_token": tok_status.refresh_token,
                                    "access_token": tok_status.access_token,
                                }
                            ),
                            expires_at=tok_status.oauth_refresh_expires_at,
                        )
            res = await sync_gmail_history(
                conn,
                email_account_id=account_id,
                access_token=gmail_access_token,
                start_history_id=row["gmail_history_id"],
                label_id=str(folders[0]) if folders else None,
                ingest_raw_mime_fn=lambda mb, raw: self.ingest_raw_email(
                    conn, account_id, mb, 0, 0, raw
                ),
            )
            total_fetched += int(res["messages_fetched"])
            total_bills += int(res["bills_created"])
            total_alerts += int(res["bank_alerts_created"])
        elif channel == "cloudflare_r2_poll" and secret_val and row["imap_host"]:
            res = await poll_r2_kv_queue(
                queue_base_url=str(row["imap_host"]),
                api_token=secret_val,
                ingest_raw_mime_fn=lambda mb, raw: self.ingest_raw_email(
                    conn, account_id, mb, 0, 0, raw
                ),
            )
            total_fetched += res["messages_fetched"]
            total_bills += res["bills_created"]
            total_alerts += res["bank_alerts_created"]

        with begin_immediate(conn):
            conn.execute(
                "UPDATE email_accounts SET last_sync_at = ?, updated_at = ? WHERE id = ?;",
                (_utc_now_iso(), _utc_now_iso(), account_id),
            )

        return {
            "account_id": account_id,
            "queued": False,
            "messages_fetched": total_fetched,
            "bills_created": total_bills,
            "bank_alerts_created": total_alerts,
        }
