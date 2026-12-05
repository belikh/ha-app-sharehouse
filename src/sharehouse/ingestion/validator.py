"""Stage 4 semantic dedup, amended-bill linking, integer GST check, 14 anomalies & auto-approve."""

from __future__ import annotations

import json
import sqlite3
import statistics
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from sharehouse.ingestion.llm_adapter import load_strict_bill_schema
from sharehouse.ingestion.qr_decoder import verify_iban_mod97, verify_swiss_qrr_mod10
from sharehouse.schemas.bills import ExtractedBill

_GST_FREE_CATEGORIES = frozenset({"water", "council_rates"})


@dataclass
class Stage4ValidationResult:
    bill: ExtractedBill
    validation_status: str  # PASS | WARN | FAIL
    bill_status: str  # DRAFT | NEEDS_REVIEW | APPROVED | PAID_ZERO
    confidence_score: float
    anomalies: list[dict[str, str]] = field(default_factory=list)
    is_semantic_duplicate: bool = False
    duplicate_bill_id: str | None = None
    supersedes_bill_id: str | None = None
    auto_approved: bool = False
    overdue_carryover_cents: int = 0
    splittable_principal_cents: int = 0
    arrears_alert_payload: dict[str, Any] | None = None


def _base_invoice_number(inv: str | None) -> str | None:
    if not inv:
        return None
    s = inv.strip().upper()
    for suffix in ("-R", "-REV", "-AMENDED", "-CORR", "R"):
        if s.endswith(suffix) and len(s) > len(suffix) + 2:
            return s[: -len(suffix)]
    return s


def _compute_taxable_new_charges_cents(payload: dict[str, Any]) -> int:
    new_charges = int(payload.get("new_charges_cents", 0))
    line_items = payload.get("line_items")
    if not isinstance(line_items, list) or not line_items:
        return max(0, new_charges)
    non_taxable_sum = 0
    for item in line_items:
        if not isinstance(item, dict):
            continue
        gst_app = item.get("gst_applicable")
        ctype = item.get("charge_type")
        amt = int(item.get("amount_cents", 0))
        if gst_app is False or ctype in {"rebate", "solar_feed_in"}:
            non_taxable_sum += amt
    # Exclude non-taxable rebates/FiT (positive or negative adjustments) from taxable subtotal
    if non_taxable_sum < 0:
        return max(0, new_charges)
    return max(0, new_charges - non_taxable_sum)


def _add_anomaly(
    anomalies: list[dict[str, str]],
    code: str,
    severity: str,
    message: str,
) -> None:
    if not any(a["code"] == code for a in anomalies):
        anomalies.append({"code": code, "severity": severity, "message": message[:500]})


def validate_and_score_bill(
    conn: sqlite3.Connection,
    raw_payload: dict[str, Any],
    *,
    vendor_row: sqlite3.Row | None = None,
    house_currency: str = "AUD",
    ocr_used: bool = False,
    ocr_mean_confidence: float | None = None,
    bill_id_for_events: str = "",
) -> Stage4ValidationResult:
    """Execute Stage 4 schema validation, semantic dedup, invariants, anomalies, and auto-approve gate."""
    payload = dict(raw_payload)
    anomalies: list[dict[str, str]] = list(payload.get("anomalies") or [])

    # 1. Strict JSON Schema + Pydantic StrictInt + datetime.date check
    schema = load_strict_bill_schema()
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    schema_errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
    if schema_errors:
        raise ValueError(f"ExtractedBill schema violation: {schema_errors[0].message}")

    bill = ExtractedBill.model_validate(payload)
    vendor_id = str(vendor_row["id"]) if vendor_row is not None else None
    inv_num = bill.utility_identifiers.invoice_number if bill.utility_identifiers else None

    # 2. Layer 3B Semantic Deduplication & Amended-Bill Linking
    if vendor_id is not None:
        if inv_num:
            dup_row = conn.execute(
                """
                SELECT id, total_amount_due_cents FROM bills
                WHERE vendor_id = ? AND invoice_number = ?
                  AND status NOT IN ('REJECTED', 'VOIDED_AMENDED')
                  AND total_amount_due_cents = ?
                LIMIT 1;
                """,
                (vendor_id, inv_num, bill.total_amount_due_cents),
            ).fetchone()
            if dup_row is not None:
                return Stage4ValidationResult(
                    bill=bill,
                    validation_status=bill.validation_status,
                    bill_status="DRAFT",
                    confidence_score=bill.confidence_score,
                    anomalies=anomalies,
                    is_semantic_duplicate=True,
                    duplicate_bill_id=str(dup_row["id"]),
                )
        elif bill.period_start and bill.period_end:
            dup_row = conn.execute(
                """
                SELECT id FROM bills
                WHERE vendor_id = ? AND period_start = ? AND period_end = ?
                  AND total_amount_due_cents = ?
                  AND status NOT IN ('REJECTED', 'VOIDED_AMENDED')
                LIMIT 1;
                """,
                (vendor_id, bill.period_start, bill.period_end, bill.total_amount_due_cents),
            ).fetchone()
            if dup_row is not None:
                return Stage4ValidationResult(
                    bill=bill,
                    validation_status=bill.validation_status,
                    bill_status="DRAFT",
                    confidence_score=bill.confidence_score,
                    anomalies=anomalies,
                    is_semantic_duplicate=True,
                    duplicate_bill_id=str(dup_row["id"]),
                )

    supersedes_bill_id: str | None = None
    if vendor_id is not None:
        prior_candidates = conn.execute(
            """
            SELECT id, invoice_number, period_start, period_end, total_amount_due_cents, status
            FROM bills
            WHERE vendor_id = ? AND status NOT IN ('REJECTED', 'VOIDED_AMENDED')
            ORDER BY issue_date DESC, created_at DESC
            LIMIT 12;
            """,
            (vendor_id,),
        ).fetchall()

        # Overdue reminder exclusion: new_charges == 0, previous_balance == prior_total, adjustments > 0
        is_overdue_reminder = False
        for prior in prior_candidates:
            if (
                bill.new_charges_cents == 0
                and bill.previous_balance_cents == int(prior["total_amount_due_cents"])
                and bill.adjustments_credits_cents > 0
            ):
                is_overdue_reminder = True
                break

        if not is_overdue_reminder:
            if bill.supersedes_invoice_number:
                for prior in prior_candidates:
                    if prior["invoice_number"] == bill.supersedes_invoice_number:
                        supersedes_bill_id = str(prior["id"])
                        break
                _add_anomaly(
                    anomalies,
                    "AMENDED_BILL_DETECTED",
                    "warn",
                    f"Amended invoice supersedes {bill.supersedes_invoice_number}",
                )
            else:
                norm_inv = _base_invoice_number(inv_num)
                for prior in prior_candidates:
                    p_inv = str(prior["invoice_number"]) if prior["invoice_number"] else None
                    p_total = int(prior["total_amount_due_cents"])
                    same_base_inv = (
                        norm_inv is not None
                        and p_inv is not None
                        and _base_invoice_number(p_inv) == norm_inv
                        and p_total != bill.total_amount_due_cents
                    )
                    same_period_new_charges = (
                        bill.period_start is not None
                        and bill.period_end is not None
                        and prior["period_start"] == bill.period_start
                        and prior["period_end"] == bill.period_end
                        and bill.new_charges_cents != 0
                        and p_total != bill.total_amount_due_cents
                    )
                    if same_base_inv or same_period_new_charges:
                        supersedes_bill_id = str(prior["id"])
                        _add_anomaly(
                            anomalies,
                            "AMENDED_BILL_DETECTED",
                            "warn",
                            f"Amended bill replaces prior bill {supersedes_bill_id}",
                        )
                        break

                # Overlapping period check (when not linked as an amendment)
                if supersedes_bill_id is None and bill.period_start and bill.period_end:
                    for prior in prior_candidates:
                        ps = prior["period_start"]
                        pe = prior["period_end"]
                        if ps and pe and bill.period_start <= pe and bill.period_end >= ps:
                            _add_anomaly(
                                anomalies,
                                "OVERLAPPING_PERIOD",
                                "warn",
                                f"Supply period overlaps existing bill {prior['id']} ({ps} to {pe})",
                            )
                            break

    # 3. Deterministic Validation Invariants
    has_fail = False
    warn_count = 0

    # Invariant 1: Balance Equation
    expected_total = (
        bill.previous_balance_cents
        - bill.payments_received_cents
        + bill.new_charges_cents
        + bill.adjustments_credits_cents
    )
    diff_cents = abs(expected_total - bill.total_amount_due_cents)
    if diff_cents == 1:
        _add_anomaly(
            anomalies,
            "ACCOUNTING_INVARIANT_MISMATCH",
            "warn",
            f"Balance equation off by 1 cent (expected {expected_total}, got {bill.total_amount_due_cents})",
        )
        warn_count += 1
    elif diff_cents > 1:
        _add_anomaly(
            anomalies,
            "ACCOUNTING_INVARIANT_MISMATCH",
            "error",
            f"Balance equation mismatch of {diff_cents} cents (expected {expected_total}, got {bill.total_amount_due_cents})",
        )
        has_fail = True

    # Invariant 2: Arrears Isolation & Payment-Not-Credited Cross-Check
    overdue_carryover_cents = max(0, bill.previous_balance_cents - bill.payments_received_cents)
    arrears_alert_payload: dict[str, Any] | None = None
    if overdue_carryover_cents > 0:
        _add_anomaly(
            anomalies,
            "ARREARS_CARRIED_OVER",
            "warn",
            f"Carried-over arrears of {overdue_carryover_cents} cents isolated from splittable principal",
        )
        warn_count += 1

        prior_paid = False
        if vendor_id is not None:
            paid_row = conn.execute(
                """
                SELECT id FROM bills
                WHERE vendor_id = ? AND status = 'PAID'
                ORDER BY issue_date DESC LIMIT 1;
                """,
                (vendor_id,),
            ).fetchone()
            prior_paid = paid_row is not None

        if prior_paid:
            _add_anomaly(
                anomalies,
                "PAYMENT_NOT_CREDITED",
                "error",
                "Prior bill was marked PAID in ShareHouse but vendor still reports previous_balance > 0",
            )
            warn_count += 1

        arrears_alert_payload = {
            "bill_id": bill_id_for_events,
            "vendor_name": bill.vendor_name,
            "currency": bill.currency,
            "previous_balance_cents": bill.previous_balance_cents,
            "payments_received_cents": bill.payments_received_cents,
            "overdue_carryover_cents": overdue_carryover_cents,
            "ledger_unpaid_vendor_cents": 0,
            "discrepancy_cents": overdue_carryover_cents,
            "new_charges_cents": bill.new_charges_cents,
            "total_amount_due_cents": bill.total_amount_due_cents,
            "prior_bill_marked_paid": prior_paid,
            "payment_not_credited_alert": prior_paid,
            "severity": "error" if prior_paid else "warn",
        }

    # Invariant 3: Pure-Integer AU 10% GST vs GST-Free Rule
    taxable_new_charges = _compute_taxable_new_charges_cents(payload)
    gst_mode = str(vendor_row["gst_mode"]) if vendor_row is not None else "gst_inclusive_10pct"
    if (
        bill.category not in _GST_FREE_CATEGORIES
        and gst_mode == "gst_inclusive_10pct"
        and taxable_new_charges > 0
        and abs(bill.tax_cents * 11 - taxable_new_charges) > 22
    ):
        _add_anomaly(
            anomalies,
            "TAX_RATE_MISMATCH",
            "warn",
            f"Tax {bill.tax_cents}c outside +/-2c tolerance for 10% GST-inclusive taxable charges {taxable_new_charges}c",
        )
        warn_count += 1

    # Invariant 4: Period Presence & Date Chronology
    if (bill.period_start is None) != (bill.period_end is None):
        _add_anomaly(
            anomalies,
            "MISSING_PERIOD_DATES",
            "error",
            "Only one of period_start / period_end is present",
        )
        has_fail = True
    else:
        chronology_bad = False
        issue_dt = date.fromisoformat(bill.issue_date)
        if bill.due_date is not None and date.fromisoformat(bill.due_date) < issue_dt:
            chronology_bad = True
        if bill.period_start is not None and bill.period_end is not None:
            ps_dt = date.fromisoformat(bill.period_start)
            pe_dt = date.fromisoformat(bill.period_end)
            if pe_dt < ps_dt or (pe_dt - ps_dt).days > 370:
                chronology_bad = True
        if chronology_bad:
            _add_anomaly(
                anomalies,
                "DATE_CHRONOLOGY_ERROR",
                "error",
                "Bill due_date < issue_date or billing period invalid (>370 days or end < start)",
            )
            has_fail = True

    # Invariant 5: Negative Credit Notes & $0.00 Statements
    is_credit_note = bill.is_credit_note or bill.total_amount_due_cents < 0
    if bill.total_amount_due_cents <= 0:
        _add_anomaly(
            anomalies,
            "ZERO_OR_CREDIT_BILL",
            "info",
            f"Statement total is {bill.total_amount_due_cents} cents (zero or credit balance)",
        )
        warn_count += 1

    # Invariant 6: Payment & Utility Reference Integrity
    if bill.payment_refs.iban and not verify_iban_mod97(bill.payment_refs.iban):
        _add_anomaly(
            anomalies,
            "ACCOUNTING_INVARIANT_MISMATCH",
            "error",
            "IBAN failed ISO 7064 Mod-97-10 checksum",
        )
        has_fail = True
    if bill.payment_refs.qrr_ref and not verify_swiss_qrr_mod10(bill.payment_refs.qrr_ref):
        _add_anomaly(
            anomalies,
            "ACCOUNTING_INVARIANT_MISMATCH",
            "error",
            "Swiss QRR reference failed recursive Mod-10 checksum",
        )
        has_fail = True

    # Estimated Meter Read
    if bill.meter_read_type == "estimated":
        _add_anomaly(
            anomalies,
            "ESTIMATED_METER_READ",
            "info",
            "Utility bill based on estimated meter read",
        )
        warn_count += 1

    # Variable CRN & Historical Spike/Drop
    if vendor_id is not None:
        if bill.payment_refs.bpay_crn:
            prior_crn_row = conn.execute(
                """
                SELECT bpay_crn FROM bills
                WHERE vendor_id = ? AND bpay_crn IS NOT NULL AND status NOT IN ('REJECTED', 'VOIDED_AMENDED')
                ORDER BY issue_date DESC, created_at DESC LIMIT 1;
                """,
                (vendor_id,),
            ).fetchone()
            if prior_crn_row and str(prior_crn_row["bpay_crn"]) != bill.payment_refs.bpay_crn:
                _add_anomaly(
                    anomalies,
                    "VARIABLE_CRN_CHANGED",
                    "warn",
                    "BPAY CRN differs from prior bill for this vendor",
                )
                warn_count += 1

        hist_rows = conn.execute(
            """
            SELECT new_charges_cents FROM bills
            WHERE vendor_id = ? AND category = ? AND new_charges_cents > 0
              AND status IN ('APPROVED', 'PARTIALLY_PAID', 'PAID')
            ORDER BY issue_date DESC, created_at DESC
            LIMIT 6;
            """,
            (vendor_id, bill.category),
        ).fetchall()
        if len(hist_rows) >= 2 and bill.new_charges_cents > 0:
            median_val = statistics.median(int(r["new_charges_cents"]) for r in hist_rows)
            if median_val > 0:
                if bill.new_charges_cents * 10 >= int(median_val * 18):
                    _add_anomaly(
                        anomalies,
                        "AMOUNT_SPIKE",
                        "warn",
                        f"New charges {bill.new_charges_cents}c >= 1.8x rolling median ({int(median_val)}c)",
                    )
                    warn_count += 1
                elif bill.new_charges_cents * 10 <= int(median_val * 3):
                    _add_anomaly(
                        anomalies,
                        "AMOUNT_DROP",
                        "warn",
                        f"New charges {bill.new_charges_cents}c <= 0.3x rolling median ({int(median_val)}c)",
                    )
                    warn_count += 1

    # OCR Low Confidence
    if ocr_used and ocr_mean_confidence is not None and ocr_mean_confidence < 0.70:
        _add_anomaly(
            anomalies,
            "OCR_LOW_CONFIDENCE",
            "warn",
            f"OCR mean word confidence {ocr_mean_confidence:.2f} below 0.70 threshold",
        )
        warn_count += 1

    # Foreign currency warning
    if bill.currency != house_currency:
        warn_count += 1

    # 4. Composite Confidence Scoring
    score = (
        1.0
        if bill.extraction_tier in {"template", "qr_deterministic", "manual"}
        else bill.confidence_score
    )
    if ocr_used:
        score -= 0.15
    if bill.category == "electricity" and (
        bill.utility_identifiers is None or not bill.utility_identifiers.nmi
    ):
        score -= 0.05
    if bill.category in {"electricity", "gas", "water"} and bill.usage is None:
        score -= 0.05
    if bill.due_date is None and bill.total_amount_due_cents > 0:
        score -= 0.10
    if bill.meter_read_type == "estimated":
        score -= 0.03
    score -= 0.15 * warn_count
    if ocr_used and ocr_mean_confidence is not None and ocr_mean_confidence < 0.70:
        score = min(score, 0.69)
    if has_fail:
        score = min(score, 0.40)
    score = round(max(0.0, min(1.0, score)), 4)

    if has_fail:
        val_status = "FAIL"
    elif anomalies or warn_count > 0:
        val_status = "WARN"
    else:
        val_status = "PASS"

    # 5. Opt-in Per-Vendor Auto-Approve Gate (strictly OFF by default)
    auto_approved = False
    if vendor_row is not None and int(vendor_row["auto_approve_enabled"]) == 1:
        try:
            allowed_tiers = set(json.loads(vendor_row["auto_approve_tiers_json"] or "[]"))
        except ValueError:
            allowed_tiers = {"qr_deterministic", "template"}
        prior_approved = int(vendor_row["prior_approved_bills_count"])
        threshold = float(vendor_row["auto_approve_threshold"])
        if (
            prior_approved >= 1
            and val_status == "PASS"
            and len(anomalies) == 0
            and bill.previous_balance_cents <= 0
            and bill.total_amount_due_cents > 0
            and not is_credit_note
            and bill.supersedes_invoice_number is None
            and supersedes_bill_id is None
            and bill.meter_read_type != "estimated"
            and score >= threshold
            and bill.extraction_tier in allowed_tiers
        ):
            auto_approved = True

    if bill.total_amount_due_cents == 0 and val_status != "FAIL":
        bill_status = "PAID_ZERO"
    elif auto_approved:
        bill_status = "APPROVED"
    else:
        bill_status = "NEEDS_REVIEW"

    # Rebuild validated ExtractedBill with final Stage 4 metadata
    payload["anomalies"] = anomalies or None
    payload["validation_status"] = val_status
    payload["confidence_score"] = score
    payload["is_credit_note"] = is_credit_note
    final_bill = ExtractedBill.model_validate(payload)

    splittable = bill.new_charges_cents + bill.adjustments_credits_cents
    return Stage4ValidationResult(
        bill=final_bill,
        validation_status=val_status,
        bill_status=bill_status,
        confidence_score=score,
        anomalies=anomalies,
        is_semantic_duplicate=False,
        supersedes_bill_id=supersedes_bill_id,
        auto_approved=auto_approved,
        overdue_carryover_cents=overdue_carryover_cents,
        splittable_principal_cents=splittable,
        arrears_alert_payload=arrears_alert_payload,
    )
