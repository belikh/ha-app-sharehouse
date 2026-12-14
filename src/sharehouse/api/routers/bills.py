"""Bills, HITL review queue, splitting preview, disputes, and recurring schedules router."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Header, Query, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from sharehouse.api.deps import (
    ApiError,
    check_idempotency_key,
    get_audit_logger,
    get_db_conn,
    get_runtime_options,
    get_service_registry,
    read_upload_bytes_capped,
    record_idempotency_key,
    require_admin,
    require_any_resident,
    require_member_or_admin,
)
from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.ha.submeter import resolve_bill_submeter_telemetry
from sharehouse.ledger.service import LedgerError, LedgerService
from sharehouse.ledger.splitting import (
    LateFeePolicy,
    SplitValidationError,
    advance_recurring_date,
    compute_bill_split,
)
from sharehouse.schemas.bills import (
    BillLineItem,
    ExtractedBill,
    PaymentRefs,
    UsageReading,
    UtilityIdentifiers,
)
from sharehouse.schemas.common import (
    BillCategory,
    BillStatus,
    CurrencyCode,
    IsoDateStr,
    MeterReadType,
    NonNegativeStrictInt64,
    PaymentMethod,
    PositiveStrictInt64,
    SplitStrategy,
    StrictInt64,
    VacancyPolicy,
)
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import (
    CallerIdentity,
    date_range_overlaps_occupancy,
    get_former_tenant_occupancy_windows,
)
from sharehouse.security.vault import VaultLockedError

router = APIRouter(tags=["Bills"])


def _is_pikepdf_error(exc: BaseException) -> bool:
    mod = sys.modules.get("pikepdf")
    return mod is not None and isinstance(exc, mod.PdfError)


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


BpsValue = Annotated[StrictInt, Field(ge=0, le=10000)]


class LineItemAssignmentDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    line_index: int = Field(ge=0)
    allocation_mode: str = Field(pattern="^(house_split|subset_split|personal_excluded)$")
    assigned_resident_ids: list[str] | None = None
    split_strategy: SplitStrategy | None = None
    split_rule: dict[str, Any] | None = None


class ManualBillCreateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vendor_name: str = Field(min_length=1, max_length=200)
    category: BillCategory
    currency: CurrencyCode
    base_currency: CurrencyCode | None = None
    issue_date: IsoDateStr
    due_date: IsoDateStr | None = None
    period_start: IsoDateStr | None = None
    period_end: IsoDateStr | None = None
    new_charges_cents: StrictInt64
    tax_cents: NonNegativeStrictInt64 = 0
    payment_method: PaymentMethod = "manual"
    paid_by_resident_id: str | None = None
    split_strategy: SplitStrategy = "equal"
    vacancy_policy: VacancyPolicy = "absorb_by_active"
    auto_post: bool = False
    participant_resident_ids: list[str] | None = None
    fixed_cents_by_resident: dict[str, NonNegativeStrictInt64] | None = None
    bps_by_resident: dict[str, BpsValue] | None = None
    line_items: list[BillLineItem] | None = None
    receipt_attachment_id: str | None = None
    fx_numerator: StrictInt = Field(default=1, ge=1)
    fx_denominator: StrictInt = Field(default=1, ge=1)
    fx_source: str | None = Field(
        default=None, pattern="^(rba_reference|card_settlement|manual_override|same_currency)$"
    )
    fx_fee_cents: NonNegativeStrictInt64 = 0
    notes: str | None = Field(default=None, max_length=1000)


class BillEditRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vendor_name: str | None = Field(default=None, min_length=1, max_length=200)
    category: BillCategory | None = None
    currency: CurrencyCode | None = None
    base_currency: CurrencyCode | None = None
    issue_date: IsoDateStr | None = None
    due_date: IsoDateStr | None = None
    period_start: IsoDateStr | None = None
    period_end: IsoDateStr | None = None
    new_charges_cents: StrictInt64 | None = None
    previous_balance_cents: StrictInt64 | None = None
    payments_received_cents: NonNegativeStrictInt64 | None = None
    adjustments_credits_cents: StrictInt64 | None = None
    tax_cents: NonNegativeStrictInt64 | None = None
    tax_rate_bps: StrictInt | None = Field(default=None, ge=0, le=10000)
    total_amount_due_cents: StrictInt64 | None = None
    is_credit_note: bool | None = None
    meter_read_type: MeterReadType | None = None
    payment_method: PaymentMethod | None = None
    paid_by_resident_id: str | None = None
    payment_refs: PaymentRefs | None = None
    utility_identifiers: UtilityIdentifiers | None = None
    usage: UsageReading | None = None
    supersedes_invoice_number: str | None = Field(default=None, min_length=1, max_length=64)
    line_items: list[BillLineItem] | None = None
    fx_numerator: StrictInt | None = Field(default=None, ge=1)
    fx_denominator: StrictInt | None = Field(default=None, ge=1)
    fx_source: str | None = Field(
        default=None, pattern="^(rba_reference|card_settlement|manual_override|same_currency)$"
    )
    fx_fee_cents: NonNegativeStrictInt64 | None = None
    notes: str | None = Field(default=None, max_length=1000)


class SplitPreviewRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    split_strategy: SplitStrategy
    vacancy_policy: VacancyPolicy
    late_fee_policy: LateFeePolicy = "shared_equal"
    use_submeter_kwh: bool = False
    submeter_wh_by_resident: dict[str, NonNegativeStrictInt64] | None = None
    fixed_cents_by_resident: dict[str, NonNegativeStrictInt64] | None = None
    bps_by_resident: dict[str, BpsValue] | None = None
    line_item_assignments: list[LineItemAssignmentDTO] | None = None
    fx_numerator: StrictInt | None = Field(default=None, ge=1)
    fx_denominator: StrictInt | None = Field(default=None, ge=1)
    fx_source: str | None = Field(
        default=None, pattern="^(rba_reference|card_settlement|manual_override|same_currency)$"
    )
    fx_fee_cents: NonNegativeStrictInt64 | None = None


class BillApproveRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    split_strategy: SplitStrategy
    vacancy_policy: VacancyPolicy
    paid_by_resident_id: str | None = None
    late_fee_policy: LateFeePolicy = "shared_equal"
    use_submeter_kwh: bool = False
    submeter_wh_by_resident: dict[str, NonNegativeStrictInt64] | None = None
    fixed_cents_by_resident: dict[str, NonNegativeStrictInt64] | None = None
    bps_by_resident: dict[str, BpsValue] | None = None
    line_item_assignments: list[LineItemAssignmentDTO] | None = None
    fx_numerator: StrictInt | None = Field(default=None, ge=1)
    fx_denominator: StrictInt | None = Field(default=None, ge=1)
    fx_source: str | None = Field(
        default=None, pattern="^(rba_reference|card_settlement|manual_override|same_currency)$"
    )
    fx_fee_cents: NonNegativeStrictInt64 | None = None
    override_memo: str | None = Field(default=None, max_length=500)


class UnlockPdfRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(min_length=1)
    save_to_vault: bool = False
    vault_label: str | None = Field(default=None, max_length=120)


class RejectBillRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class DisputeBillRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)
    proposed_principal_cents: StrictInt64 | None = None


class ResolveDisputeRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolution: str = Field(pattern="^(dismiss|amend_and_repost)$")
    memo: str = Field(min_length=1, max_length=500)
    replacement_new_charges_cents: StrictInt64 | None = None
    replacement_adjustments_credits_cents: StrictInt64 | None = None


class AddBillCommentRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=2000)


class RecurringScheduleCreateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vendor_id: str | None = None
    title: str = Field(min_length=1, max_length=200)
    category: BillCategory
    cadence: str = Field(pattern="^(weekly|fortnightly|monthly|quarterly|annual)$")
    rrule: str = Field(min_length=1)
    next_run_date: IsoDateStr
    amount_cents: PositiveStrictInt64
    currency: CurrencyCode
    split_strategy: SplitStrategy = "equal"
    split_rule: dict[str, Any] = Field(default_factory=dict)
    vacancy_policy: VacancyPolicy = "absorb_by_active"
    payment_method: PaymentMethod = "manual"
    paid_by_resident_id: str | None = None
    auto_post: bool = False


class RecurringScheduleUpdateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    cadence: str | None = Field(
        default=None, pattern="^(weekly|fortnightly|monthly|quarterly|annual)$"
    )
    rrule: str | None = Field(default=None, min_length=1)
    next_run_date: IsoDateStr | None = None
    amount_cents: PositiveStrictInt64 | None = None
    split_strategy: SplitStrategy | None = None
    split_rule: dict[str, Any] | None = None
    auto_post: bool | None = None
    is_active: bool | None = None


def _get_ledger_service(registry: ServiceRegistry) -> LedgerService:
    if isinstance(registry.ledger, LedgerService):
        return registry.ledger
    return LedgerService(registry=registry)


def _row_to_extracted_bill(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    if row["extracted_payload_json"]:
        try:
            payload = json.loads(str(row["extracted_payload_json"]))
            if isinstance(payload, dict) and "vendor_name" in payload:
                return payload
        except ValueError:
            pass

    line_rows = conn.execute(
        """
        SELECT description, charge_type, quantity, unit, amount_cents, gst_applicable,
               allocation_mode, assigned_resident_ids_json, split_rule_json
        FROM bill_line_items
        WHERE bill_id = ?
        ORDER BY line_order ASC, id ASC;
        """,
        (str(row["id"]),),
    ).fetchall()
    line_items = [
        {
            "description": str(lr["description"]),
            "charge_type": str(lr["charge_type"]),
            "quantity": lr["quantity"],
            "unit": lr["unit"],
            "amount_cents": int(lr["amount_cents"]),
            "gst_applicable": (
                bool(int(lr["gst_applicable"])) if lr["gst_applicable"] is not None else None
            ),
            "allocation_mode": str(lr["allocation_mode"]),
            "assigned_resident_ids": json.loads(str(lr["assigned_resident_ids_json"] or "[]"))
            or None,
            "split_rule": json.loads(str(lr["split_rule_json"] or "{}")),
        }
        for lr in line_rows
    ]

    anomalies = json.loads(str(row["anomalies_json"] or "[]"))
    field_confidences = (
        json.loads(str(row["field_confidences_json"])) if row["field_confidences_json"] else None
    )
    source_metadata = (
        json.loads(str(row["source_metadata_json"])) if row["source_metadata_json"] else None
    )
    usage = (
        {"quantity": float(row["usage_quantity"]), "unit": str(row["usage_unit"])}
        if row["usage_quantity"] is not None and row["usage_unit"] is not None
        else None
    )
    utility_identifiers = None
    if any(row[c] is not None for c in ("nmi", "mirn_dpi", "account_ref", "invoice_number")):
        utility_identifiers = {
            "nmi": row["nmi"],
            "mirn_dpi": row["mirn_dpi"],
            "account_ref": row["account_ref"],
            "invoice_number": row["invoice_number"],
        }

    extracted = ExtractedBill(
        schema_version=str(row["schema_version"]),
        vendor_name=str(row["vendor_name"]),
        category=row["category"],
        currency=str(row["currency"]),
        issue_date=str(row["issue_date"]),
        due_date=row["due_date"],
        period_start=row["period_start"],
        period_end=row["period_end"],
        new_charges_cents=int(row["new_charges_cents"]),
        previous_balance_cents=int(row["previous_balance_cents"]),
        payments_received_cents=int(row["payments_received_cents"]),
        adjustments_credits_cents=int(row["adjustments_credits_cents"]),
        tax_cents=int(row["tax_cents"]),
        total_amount_due_cents=int(row["total_amount_due_cents"]),
        meter_read_type=row["meter_read_type"],
        payment_method=row["payment_method"],
        extraction_tier=row["extraction_tier"],
        confidence_score=float(row["confidence_score"]),
        validation_status=row["validation_status"],
        payment_refs=PaymentRefs(
            bpay_biller_code=row["bpay_biller_code"],
            bpay_crn=row["bpay_crn"],
            bpay_crn_type=row["bpay_crn_type"],
            bsb=row["bsb"],
            account_number=row["account_number"],
            payid_type=row["payid_type"],
            payid_value=row["payid_value"],
            iban=row["iban"],
            epc_qr_ref=row["epc_qr_ref"],
            qrr_ref=row["qrr_ref"],
        ),
        utility_identifiers=(
            UtilityIdentifiers.model_validate(utility_identifiers) if utility_identifiers else None
        ),
        usage=UsageReading.model_validate(usage) if usage else None,
        line_items=[BillLineItem.model_validate(li) for li in line_items] if line_items else None,
        anomalies=anomalies or None,
        supersedes_invoice_number=row["supersedes_invoice_number"],
        is_credit_note=bool(int(row["is_credit_note"])),
        tax_rate_bps=row["tax_rate_bps"],
        field_confidences=field_confidences,
        source_metadata=source_metadata,
        fx_metadata={
            "base_currency": str(row["base_currency"]),
            "fx_numerator": int(row["fx_numerator"]),
            "fx_denominator": int(row["fx_denominator"]),
            "fx_source": row["fx_source"],
            "fx_fee_cents": int(row["fx_fee_cents"]),
        },
        notes=row["notes"],
    )
    return extracted.model_dump(mode="json")


def _load_bill_detail(conn: sqlite3.Connection, bill_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM bills WHERE id = ?;", (bill_id,)).fetchone()
    if row is None:
        raise ApiError(404, "bill_not_found", f"Bill {bill_id!r} not found")

    split_rows = conn.execute(
        """
        SELECT id, target_type, resident_id, occupied_days, total_period_days,
               share_cents, paid_cents, cent_debt_delta_micro_units, status
        FROM bill_splits
        WHERE bill_id = ?
        ORDER BY target_type ASC, resident_id ASC;
        """,
        (bill_id,),
    ).fetchall()
    shares = [
        {
            "id": str(sr["id"]),
            "target_type": str(sr["target_type"]),
            "resident_id": sr["resident_id"],
            "occupied_days": int(sr["occupied_days"]),
            "total_period_days": int(sr["total_period_days"]),
            "share_cents": int(sr["share_cents"]),
            "paid_cents": int(sr["paid_cents"]),
            "cent_debt_delta_micro_units": int(sr["cent_debt_delta_micro_units"]),
            "status": str(sr["status"]),
        }
        for sr in split_rows
    ]

    comment_rows = conn.execute(
        """
        SELECT id, bill_id, author_resident_id, body, created_at
        FROM bill_comments
        WHERE bill_id = ?
        ORDER BY created_at ASC;
        """,
        (bill_id,),
    ).fetchall()
    comments = [
        {
            "id": str(cr["id"]),
            "bill_id": str(cr["bill_id"]),
            "author_resident_id": str(cr["author_resident_id"]),
            "body": str(cr["body"]),
            "created_at": str(cr["created_at"]),
        }
        for cr in comment_rows
    ]

    pdf_pw_req = False
    if row["primary_attachment_id"]:
        att = conn.execute(
            "SELECT unlock_status FROM bill_attachments WHERE id = ?;",
            (str(row["primary_attachment_id"]),),
        ).fetchone()
        if att is not None and str(att["unlock_status"]) == "PASSWORD_REQUIRED":
            pdf_pw_req = True

    splittable = int(row["splittable_principal_cents"])
    overdue = int(row["previous_balance_cents"]) - int(row["payments_received_cents"])

    return {
        "id": str(row["id"]),
        "status": str(row["status"]),
        "vendor_id": row["vendor_id"],
        "recurring_schedule_id": row["recurring_schedule_id"],
        "supersedes_bill_id": row["supersedes_bill_id"],
        "personal_excluded_cents": int(row["personal_excluded_cents"]),
        "splittable_principal_cents": splittable,
        "overdue_carryover_cents": overdue,
        "base_currency": str(row["base_currency"]),
        "fx_numerator": int(row["fx_numerator"]),
        "fx_denominator": int(row["fx_denominator"]),
        "fx_rate_micros": int(row["fx_rate_micros"]),
        "fx_source": row["fx_source"],
        "base_splittable_principal_cents": row["base_splittable_principal_cents"],
        "fx_fee_cents": int(row["fx_fee_cents"]),
        "pdf_password_required": pdf_pw_req,
        "extracted": _row_to_extracted_bill(conn, row),
        "shares": shares,
        "comments": comments,
    }


def _assert_bill_visible_to_caller(
    conn: sqlite3.Connection,
    identity: CallerIdentity,
    bill_row: sqlite3.Row,
) -> None:
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot access household bills")
    if identity.role == "former_tenant":
        windows = get_former_tenant_occupancy_windows(conn, identity.resident_id)
        if not date_range_overlaps_occupancy(
            windows,
            bill_row["period_start"],
            bill_row["period_end"],
            fallback_date=str(bill_row["issue_date"]),
        ):
            raise ApiError(
                403,
                "outside_occupancy_window",
                "Former tenant cannot access bills outside their occupancy window",
            )


@router.post("/api/v1/bills/upload")
async def upload_bill_attachment(
    file: UploadFile = File(...),
    category: BillCategory | None = Form(default=None),
    notes: str | None = Form(default=None, max_length=1000),
    identity: CallerIdentity = Depends(require_member_or_admin),
    options: RuntimeOptions = Depends(get_runtime_options),
    registry: ServiceRegistry = Depends(get_service_registry),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    raw_bytes = await read_upload_bytes_capped(file, options.max_upload_mb)
    if registry.ingestion is None:
        raise ApiError(
            503,
            "ingestion_unavailable",
            "Bill ingestion pipeline service is not available",
        )
    try:
        result = await registry.ingestion.ingest_uploaded_bill(
            conn,
            raw_bytes,
            file.filename or "upload.pdf",
            file.content_type or "application/octet-stream",
            identity.resident_id,
            category=category,
            notes=notes,
        )
    except ValueError as exc:
        msg = str(exc)
        if "Unsupported file magic type" in msg:
            raise ApiError(415, "unsupported_media_type", msg) from exc
        raise ApiError(422, "unprocessable_bill_upload", msg) from exc
    except VaultLockedError as exc:
        raise ApiError(423, "vault_locked", str(exc)) from exc
    except Exception as exc:
        if _is_pikepdf_error(exc):
            raise ApiError(422, "invalid_pdf", f"Invalid or corrupted PDF: {exc}") from exc
        raise

    is_dup = bool(result.get("duplicate", result.get("_duplicate", False)))
    bill_id = result.get("bill_id") or result.get("id")
    if isinstance(bill_id, str) and "extracted" not in result:
        content = _load_bill_detail(conn, bill_id)
    else:
        content = dict(result)
        content.pop("_duplicate", None)
    return JSONResponse(status_code=200 if is_dup else 201, content=content)


@router.get("/api/v1/bills")
def list_bills(
    status: BillStatus | None = Query(default=None),
    category: BillCategory | None = Query(default=None),
    vendor_id: str | None = Query(default=None),
    from_date: IsoDateStr | None = Query(default=None),
    to_date: IsoDateStr | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot list household bills")

    clauses = ["house_id = 'default'"]
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if category is not None:
        clauses.append("category = ?")
        params.append(category)
    if vendor_id is not None:
        clauses.append("vendor_id = ?")
        params.append(vendor_id)
    if from_date is not None:
        clauses.append("issue_date >= ?")
        params.append(from_date)
    if to_date is not None:
        clauses.append("issue_date <= ?")
        params.append(to_date)

    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"SELECT * FROM bills WHERE {where_sql} ORDER BY issue_date DESC, created_at DESC;",
        tuple(params),
    ).fetchall()

    if identity.role == "former_tenant":
        windows = get_former_tenant_occupancy_windows(conn, identity.resident_id)
        rows = [
            r
            for r in rows
            if date_range_overlaps_occupancy(
                windows, r["period_start"], r["period_end"], fallback_date=str(r["issue_date"])
            )
        ]

    total = len(rows)
    sliced = rows[offset : offset + limit]
    return {
        "total": total,
        "items": [_load_bill_detail(conn, str(r["id"])) for r in sliced],
    }


@router.post("/api/v1/bills", status_code=201)
def create_manual_bill(
    body: ManualBillCreateDTO,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
    audit: AuditLogger = Depends(get_audit_logger),
) -> Response:
    if body.due_date is not None and body.due_date < body.issue_date:
        raise ApiError(400, "invalid_dates", "due_date must be >= issue_date")
    if (body.period_start is None) != (body.period_end is None):
        raise ApiError(400, "invalid_period", "period_start and period_end must both be set")
    if body.period_start and body.period_end and body.period_end < body.period_start:
        raise ApiError(400, "invalid_period", "period_end must be >= period_start")

    endpoint_tag = "POST:/api/v1/bills"
    cached = check_idempotency_key(
        conn,
        resident_id=identity.resident_id,
        endpoint=endpoint_tag,
        idempotency_key=idempotency_key,
    )
    if cached is not None and cached[1]:
        return JSONResponse(status_code=cached[0], content=_load_bill_detail(conn, cached[1]))

    bill_id = f"bill_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    personal_excl = 0
    if body.line_items:
        for li in body.line_items:
            if li.allocation_mode == "personal_excluded" and li.amount_cents > 0:
                personal_excl += li.amount_cents

    with begin_immediate(conn):
        hs = conn.execute(
            "SELECT default_currency, peer_approve_bills_enabled FROM house_settings WHERE house_id = 'default';"
        ).fetchone()
        base_currency = body.base_currency or (str(hs["default_currency"]) if hs else body.currency)
        fx_src = body.fx_source or (
            "same_currency" if body.currency == base_currency else "manual_override"
        )

        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, primary_attachment_id, vendor_name, category,
                currency, base_currency, fx_numerator, fx_denominator, fx_source, fx_fee_cents,
                issue_date, due_date, period_start, period_end,
                new_charges_cents, previous_balance_cents, payments_received_cents,
                adjustments_credits_cents, personal_excluded_cents, tax_cents,
                total_amount_due_cents, is_credit_note, meter_read_type, payment_method,
                paid_by_resident_id, extraction_tier, confidence_score, validation_status,
                status, split_strategy, vacancy_policy_applied, notes, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, ?, 'not_applicable', ?, ?, 'manual', 1.0, 'PASS', 'NEEDS_REVIEW', ?, ?, ?, ?, ?);
            """,
            (
                bill_id,
                body.receipt_attachment_id,
                body.vendor_name,
                body.category,
                body.currency,
                base_currency,
                body.fx_numerator,
                body.fx_denominator,
                fx_src,
                body.fx_fee_cents,
                body.issue_date,
                body.due_date,
                body.period_start,
                body.period_end,
                body.new_charges_cents,
                personal_excl,
                body.tax_cents,
                body.new_charges_cents,
                1 if body.new_charges_cents < 0 else 0,
                body.payment_method,
                body.paid_by_resident_id,
                body.split_strategy,
                body.vacancy_policy,
                body.notes,
                now_iso,
                now_iso,
            ),
        )

        if body.line_items:
            for idx, li in enumerate(body.line_items):
                conn.execute(
                    """
                    INSERT INTO bill_line_items (
                        bill_id, line_order, description, charge_type, quantity, unit,
                        amount_cents, gst_applicable, allocation_mode, assigned_resident_ids_json,
                        split_rule_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        bill_id,
                        idx,
                        li.description,
                        li.charge_type,
                        li.quantity,
                        li.unit,
                        li.amount_cents,
                        (1 if li.gst_applicable else 0) if li.gst_applicable is not None else None,
                        li.allocation_mode or "house_split",
                        json.dumps(li.assigned_resident_ids or []),
                        json.dumps(li.split_rule or {"strategy": "equal"}),
                    ),
                )

        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="bill.created_manual",
                entity_type="bill",
                entity_id=bill_id,
                diff={"vendor_name": body.vendor_name, "new_charges_cents": body.new_charges_cents},
                in_existing_transaction=True,
            )

        if body.auto_post:
            peer_ok = hs is not None and int(hs["peer_approve_bills_enabled"]) == 1
            if identity.role != "admin" and not peer_ok:
                raise ApiError(
                    403,
                    "forbidden_auto_post",
                    "Only admins can auto_post manual bills unless peer_approve_bills_enabled is true",
                )
            ledger = _get_ledger_service(registry)
            try:
                ledger.post_bill_approval(
                    conn,
                    bill_id,
                    identity.ha_user_id or identity.resident_id,
                    identity.auth_channel,
                    split_strategy=body.split_strategy,
                    vacancy_policy=body.vacancy_policy,
                    paid_by_resident_id=body.paid_by_resident_id,
                    fixed_cents_by_resident=(
                        dict(body.fixed_cents_by_resident) if body.fixed_cents_by_resident else None
                    ),
                    bps_by_resident=dict(body.bps_by_resident) if body.bps_by_resident else None,
                    participant_resident_ids=body.participant_resident_ids,
                    in_existing_transaction=True,
                )
            except (LedgerError, SplitValidationError) as exc:
                raise ApiError(422, "split_error", str(exc)) from exc

        record_idempotency_key(
            conn,
            resident_id=identity.resident_id,
            endpoint=endpoint_tag,
            idempotency_key=idempotency_key,
            response_status=201,
            resource_id=bill_id,
        )

    return JSONResponse(status_code=201, content=_load_bill_detail(conn, bill_id))


@router.get("/api/v1/bills/review-queue")
def get_bill_review_queue(
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT id FROM bills
        WHERE house_id = 'default' AND status IN ('DRAFT', 'NEEDS_REVIEW')
        ORDER BY COALESCE(due_date, issue_date) ASC, created_at ASC;
        """
    ).fetchall()
    items = [_load_bill_detail(conn, str(r["id"])) for r in rows]
    return {"count": len(items), "items": items}


@router.get("/api/v1/bills/{bill_id}")
def get_bill(
    bill_id: str,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM bills WHERE id = ?;", (bill_id,)).fetchone()
    if row is None:
        raise ApiError(404, "bill_not_found", f"Bill {bill_id!r} not found")
    _assert_bill_visible_to_caller(conn, identity, row)
    return _load_bill_detail(conn, bill_id)


@router.patch("/api/v1/bills/{bill_id}")
def edit_draft_bill(
    bill_id: str,
    body: BillEditRequestDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    updates = body.model_dump(exclude_unset=True)
    now_iso = _utc_now_iso()

    with begin_immediate(conn):
        cur = conn.execute("SELECT * FROM bills WHERE id = ?;", (bill_id,)).fetchone()
        if cur is None:
            raise ApiError(404, "bill_not_found", f"Bill {bill_id!r} not found")
        if str(cur["status"]) not in ("DRAFT", "NEEDS_REVIEW"):
            raise ApiError(
                409,
                "bill_immutable",
                f"Bill in status {cur['status']!r} cannot be edited; use amendment/reversal",
            )

        # Replace line items if provided
        personal_excl = int(cur["personal_excluded_cents"])
        if body.line_items is not None:
            conn.execute("DELETE FROM bill_line_items WHERE bill_id = ?;", (bill_id,))
            personal_excl = 0
            for idx, li in enumerate(body.line_items):
                if li.allocation_mode == "personal_excluded" and li.amount_cents > 0:
                    personal_excl += li.amount_cents
                conn.execute(
                    """
                    INSERT INTO bill_line_items (
                        bill_id, line_order, description, charge_type, quantity, unit,
                        amount_cents, gst_applicable, allocation_mode, assigned_resident_ids_json,
                        split_rule_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        bill_id,
                        idx,
                        li.description,
                        li.charge_type,
                        li.quantity,
                        li.unit,
                        li.amount_cents,
                        (1 if li.gst_applicable else 0) if li.gst_applicable is not None else None,
                        li.allocation_mode or "house_split",
                        json.dumps(li.assigned_resident_ids or []),
                        json.dumps(li.split_rule or {"strategy": "equal"}),
                    ),
                )

        col_values: dict[str, Any] = {
            "personal_excluded_cents": personal_excl,
            "updated_at": now_iso,
        }
        direct_cols = (
            "vendor_name",
            "category",
            "currency",
            "base_currency",
            "issue_date",
            "due_date",
            "period_start",
            "period_end",
            "new_charges_cents",
            "previous_balance_cents",
            "payments_received_cents",
            "adjustments_credits_cents",
            "tax_cents",
            "tax_rate_bps",
            "total_amount_due_cents",
            "meter_read_type",
            "payment_method",
            "paid_by_resident_id",
            "supersedes_invoice_number",
            "fx_numerator",
            "fx_denominator",
            "fx_source",
            "fx_fee_cents",
            "notes",
        )
        for col in direct_cols:
            if col in updates:
                col_values[col] = updates[col]
        if "is_credit_note" in updates:
            col_values["is_credit_note"] = 1 if updates["is_credit_note"] else 0

        if body.payment_refs is not None:
            pr = body.payment_refs
            col_values.update(
                {
                    "bpay_biller_code": pr.bpay_biller_code,
                    "bpay_crn": pr.bpay_crn,
                    "bpay_crn_type": pr.bpay_crn_type,
                    "bsb": pr.bsb,
                    "account_number": pr.account_number,
                    "payid_type": pr.payid_type,
                    "payid_value": pr.payid_value,
                    "iban": pr.iban,
                    "epc_qr_ref": pr.epc_qr_ref,
                    "qrr_ref": pr.qrr_ref,
                }
            )
        if body.utility_identifiers is not None:
            ui = body.utility_identifiers
            col_values.update(
                {
                    "nmi": ui.nmi,
                    "mirn_dpi": ui.mirn_dpi,
                    "account_ref": ui.account_ref,
                    "invoice_number": ui.invoice_number,
                }
            )
        if "usage" in updates:
            if body.usage is None:
                col_values["usage_quantity"] = None
                col_values["usage_unit"] = None
            else:
                col_values["usage_quantity"] = body.usage.quantity
                col_values["usage_unit"] = body.usage.unit

        # Re-run Stage 4 accounting & chronology checks
        eff_prev = int(col_values.get("previous_balance_cents", cur["previous_balance_cents"]))
        eff_pmts = int(col_values.get("payments_received_cents", cur["payments_received_cents"]))
        eff_new = int(col_values.get("new_charges_cents", cur["new_charges_cents"]))
        eff_adj = int(col_values.get("adjustments_credits_cents", cur["adjustments_credits_cents"]))
        eff_tot = int(col_values.get("total_amount_due_cents", cur["total_amount_due_cents"]))
        eff_issue = str(col_values.get("issue_date", cur["issue_date"]))
        eff_due = col_values.get("due_date", cur["due_date"])
        eff_ps = col_values.get("period_start", cur["period_start"])
        eff_pe = col_values.get("period_end", cur["period_end"])

        math_ok = (eff_prev - eff_pmts + eff_new + eff_adj) == eff_tot
        due_ok = eff_due is None or str(eff_due) >= eff_issue
        period_ok = (eff_ps is None and eff_pe is None) or (
            eff_ps is not None and eff_pe is not None and str(eff_pe) >= str(eff_ps)
        )
        if not (math_ok and due_ok and period_ok):
            col_values["validation_status"] = "FAIL"
        elif (eff_prev - eff_pmts) > 0:
            col_values["validation_status"] = "WARN"
        else:
            col_values["validation_status"] = "PASS"

        # Clear stale extracted_payload_json so _row_to_extracted_bill rebuilds freshly
        col_values["extracted_payload_json"] = None

        set_sql = ", ".join(f"{k} = ?" for k in col_values)
        conn.execute(
            f"UPDATE bills SET {set_sql} WHERE id = ?;",
            (*col_values.values(), bill_id),
        )
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="bill.edited",
                entity_type="bill",
                entity_id=bill_id,
                diff={"updated_fields": sorted(updates.keys())},
                in_existing_transaction=True,
            )

    return _load_bill_detail(conn, bill_id)


@router.post("/api/v1/bills/{bill_id}/unlock-pdf")
async def unlock_bill_pdf(
    bill_id: str,
    body: UnlockPdfRequestDTO,
    identity: CallerIdentity = Depends(require_admin),
    registry: ServiceRegistry = Depends(get_service_registry),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    if registry.ingestion is None:
        raise ApiError(503, "ingestion_unavailable", "Bill ingestion service is not available")
    try:
        res = await registry.ingestion.unlock_bill_pdf(
            conn,
            bill_id,
            body.password,
            body.save_to_vault,
            identity.resident_id,
        )
    except FileNotFoundError as exc:
        raise ApiError(404, "attachment_not_found", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(400, "invalid_pdf_password", str(exc)) from exc
    except VaultLockedError as exc:
        raise ApiError(423, "vault_locked", str(exc)) from exc
    except Exception as exc:
        if _is_pikepdf_error(exc):
            raise ApiError(422, "invalid_pdf", f"Invalid or corrupted PDF: {exc}") from exc
        raise
    if "extracted" in res:
        return res
    return _load_bill_detail(conn, bill_id)


@router.post("/api/v1/bills/{bill_id}/ocr-remaining-pages", status_code=202)
async def ocr_remaining_bill_pages(
    bill_id: str,
    identity: CallerIdentity = Depends(require_admin),
    registry: ServiceRegistry = Depends(get_service_registry),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    if registry.ingestion is None:
        raise ApiError(503, "ingestion_unavailable", "Bill ingestion service is not available")
    try:
        res = await registry.ingestion.ocr_remaining_pages(conn, bill_id, identity.resident_id)
    except FileNotFoundError as exc:
        raise ApiError(404, "attachment_not_found", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(409, "pdf_locked_or_invalid", str(exc)) from exc
    except VaultLockedError as exc:
        raise ApiError(423, "vault_locked", str(exc)) from exc
    except Exception as exc:
        if _is_pikepdf_error(exc):
            raise ApiError(422, "invalid_pdf", f"Invalid or corrupted PDF: {exc}") from exc
        raise
    if "extracted" in res:
        return res
    return _load_bill_detail(conn, bill_id)


async def _resolve_submeter_inputs(
    conn: sqlite3.Connection,
    registry: ServiceRegistry,
    *,
    bill_id: str,
    split_strategy: SplitStrategy,
    use_submeter_kwh: bool,
    explicit_wh_by_resident: dict[str, int] | None,
) -> tuple[dict[str, int] | None, float | None, float | None, list[dict[str, Any]]]:
    needs_submeter = split_strategy == "ha_submeter_kwh" or (
        split_strategy == "hybrid_supply_plus_usage" and use_submeter_kwh
    )
    if not needs_submeter:
        return None, None, None, []
    if explicit_wh_by_resident is not None:
        return dict(explicit_wh_by_resident), None, None, []

    bill_row = conn.execute(
        "SELECT house_id, period_start, period_end FROM bills WHERE id = ?;",
        (bill_id,),
    ).fetchone()
    if bill_row is None:
        return None, None, None, []

    core_client = registry.extra.get("core_client")
    telemetry = await resolve_bill_submeter_telemetry(
        conn,
        core_client=core_client,
        house_id=str(bill_row["house_id"]),
        period_start=bill_row["period_start"],
        period_end=bill_row["period_end"],
    )
    return (
        dict(telemetry.wh_by_resident),
        telemetry.coverage_pct,
        telemetry.max_gap_hours,
        [entry.to_dict() for entry in telemetry.breakdown],
    )


@router.post("/api/v1/bills/{bill_id}/split-preview")
async def preview_bill_split(
    bill_id: str,
    body: SplitPreviewRequestDTO,
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    (
        submeter_wh,
        submeter_coverage_pct,
        submeter_max_gap_hours,
        submeter_breakdown,
    ) = await _resolve_submeter_inputs(
        conn,
        registry,
        bill_id=bill_id,
        split_strategy=body.split_strategy,
        use_submeter_kwh=body.use_submeter_kwh,
        explicit_wh_by_resident=(
            dict(body.submeter_wh_by_resident) if body.submeter_wh_by_resident is not None else None
        ),
    )
    try:
        res = compute_bill_split(
            conn,
            bill_id=bill_id,
            split_strategy=body.split_strategy,
            vacancy_policy=body.vacancy_policy,
            late_fee_policy=body.late_fee_policy,
            use_submeter_kwh=body.use_submeter_kwh,
            fixed_cents_by_resident=(
                dict(body.fixed_cents_by_resident) if body.fixed_cents_by_resident else None
            ),
            bps_by_resident=dict(body.bps_by_resident) if body.bps_by_resident else None,
            line_item_assignments=(
                [li.model_dump(mode="json") for li in body.line_item_assignments]
                if body.line_item_assignments
                else None
            ),
            submeter_wh_by_resident=submeter_wh,
            submeter_coverage_pct=submeter_coverage_pct,
            submeter_max_gap_hours=submeter_max_gap_hours,
            fx_numerator=body.fx_numerator,
            fx_denominator=body.fx_denominator,
            fx_fee_cents=body.fx_fee_cents,
        )
    except SplitValidationError as exc:
        raise ApiError(422, "invalid_split_parameters", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(404, "bill_not_found", str(exc)) from exc

    return {
        "bill_id": res.bill_id,
        "splittable_principal_cents": res.splittable_principal_cents,
        "personal_excluded_cents": res.personal_excluded_cents,
        "currency": res.currency,
        "base_currency": res.base_currency,
        "base_splittable_principal_cents": res.base_splittable_principal_cents,
        "vacancy_absorbed_cents": res.vacancy_absorbed_cents,
        "shares": [
            {
                "id": f"preview_{idx}",
                "target_type": sh.target_type,
                "resident_id": sh.resident_id,
                "occupied_days": sh.occupied_days,
                "total_period_days": sh.total_period_days,
                "share_cents": sh.share_cents,
                "paid_cents": 0,
                "cent_debt_delta_micro_units": sh.cent_debt_delta_micro_units,
                "status": "OPEN",
            }
            for idx, sh in enumerate(res.shares)
        ],
        "flags": list(res.flags),
        "submeter_breakdown": submeter_breakdown,
    }


@router.post("/api/v1/bills/{bill_id}/approve")
async def approve_bill(
    bill_id: str,
    body: BillApproveRequestDTO,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    hs = conn.execute(
        "SELECT peer_approve_bills_enabled FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    peer_ok = hs is not None and int(hs["peer_approve_bills_enabled"]) == 1
    if identity.role != "admin" and not peer_ok:
        raise ApiError(403, "forbidden_role", "Only admins may approve bills")

    bill_row = conn.execute(
        "SELECT id, supersedes_bill_id FROM bills WHERE id = ?;",
        (bill_id,),
    ).fetchone()
    if bill_row is None:
        raise ApiError(404, "bill_not_found", f"Bill {bill_id!r} not found")

    (
        submeter_wh,
        submeter_coverage_pct,
        submeter_max_gap_hours,
        _submeter_breakdown,
    ) = await _resolve_submeter_inputs(
        conn,
        registry,
        bill_id=bill_id,
        split_strategy=body.split_strategy,
        use_submeter_kwh=body.use_submeter_kwh,
        explicit_wh_by_resident=(
            dict(body.submeter_wh_by_resident) if body.submeter_wh_by_resident is not None else None
        ),
    )

    ledger = _get_ledger_service(registry)
    actor_id = identity.ha_user_id or identity.resident_id
    try:
        supersedes_id = bill_row["supersedes_bill_id"]
        if supersedes_id:
            old_row = conn.execute(
                "SELECT status FROM bills WHERE id = ?;", (str(supersedes_id),)
            ).fetchone()
            if old_row is not None and str(old_row["status"]) == "PAID":
                raise ApiError(
                    409,
                    "bill_already_paid",
                    f"Superseded bill {supersedes_id!r} is already PAID and cannot be voided; issue a credit note or adjustment instead",
                )
            if old_row is not None and str(old_row["status"]) in (
                "APPROVED",
                "PARTIALLY_PAID",
                "DISPUTED",
                "PAID_ZERO",
            ):
                ledger.reverse_and_replace_bill(
                    conn,
                    str(supersedes_id),
                    bill_id,
                    actor_id,
                    identity.auth_channel,
                    memo=body.override_memo or "Amended bill approval",
                    split_strategy=body.split_strategy,
                    vacancy_policy=body.vacancy_policy,
                    paid_by_resident_id=body.paid_by_resident_id,
                    late_fee_policy=body.late_fee_policy,
                    use_submeter_kwh=body.use_submeter_kwh,
                    fixed_cents_by_resident=(
                        dict(body.fixed_cents_by_resident) if body.fixed_cents_by_resident else None
                    ),
                    bps_by_resident=dict(body.bps_by_resident) if body.bps_by_resident else None,
                    line_item_assignments=(
                        [li.model_dump(mode="json") for li in body.line_item_assignments]
                        if body.line_item_assignments
                        else None
                    ),
                    fx_numerator=body.fx_numerator,
                    fx_denominator=body.fx_denominator,
                    fx_source=body.fx_source,
                    fx_fee_cents=body.fx_fee_cents,
                    submeter_wh_by_resident=submeter_wh,
                    submeter_coverage_pct=submeter_coverage_pct,
                    submeter_max_gap_hours=submeter_max_gap_hours,
                )
                return _load_bill_detail(conn, bill_id)

        ledger.post_bill_approval(
            conn,
            bill_id,
            actor_id,
            identity.auth_channel,
            split_strategy=body.split_strategy,
            vacancy_policy=body.vacancy_policy,
            paid_by_resident_id=body.paid_by_resident_id,
            late_fee_policy=body.late_fee_policy,
            use_submeter_kwh=body.use_submeter_kwh,
            fixed_cents_by_resident=(
                dict(body.fixed_cents_by_resident) if body.fixed_cents_by_resident else None
            ),
            bps_by_resident=dict(body.bps_by_resident) if body.bps_by_resident else None,
            line_item_assignments=(
                [li.model_dump(mode="json") for li in body.line_item_assignments]
                if body.line_item_assignments
                else None
            ),
            fx_numerator=body.fx_numerator,
            fx_denominator=body.fx_denominator,
            fx_source=body.fx_source,
            fx_fee_cents=body.fx_fee_cents,
            submeter_wh_by_resident=submeter_wh,
            submeter_coverage_pct=submeter_coverage_pct,
            submeter_max_gap_hours=submeter_max_gap_hours,
            override_memo=body.override_memo,
        )
    except LedgerError as exc:
        raise ApiError(exc.status_code, exc.code, exc.message) from exc
    except SplitValidationError as exc:
        raise ApiError(422, "invalid_split_parameters", str(exc)) from exc

    return _load_bill_detail(conn, bill_id)


@router.post("/api/v1/bills/{bill_id}/reject")
def reject_bill(
    bill_id: str,
    body: RejectBillRequestDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        cur = conn.execute("SELECT status FROM bills WHERE id = ?;", (bill_id,)).fetchone()
        if cur is None:
            raise ApiError(404, "bill_not_found", f"Bill {bill_id!r} not found")
        if str(cur["status"]) not in ("DRAFT", "NEEDS_REVIEW"):
            raise ApiError(
                409, "bill_not_rejectable", f"Cannot reject bill in status {cur['status']!r}"
            )
        conn.execute(
            "UPDATE bills SET status = 'REJECTED', notes = ?, updated_at = ? WHERE id = ?;",
            (body.reason, now_iso, bill_id),
        )
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="bill.rejected",
                entity_type="bill",
                entity_id=bill_id,
                diff={"reason": body.reason},
                in_existing_transaction=True,
            )
    return _load_bill_detail(conn, bill_id)


@router.post("/api/v1/bills/{bill_id}/dispute")
def dispute_bill(
    bill_id: str,
    body: DisputeBillRequestDTO,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    dispute_id = f"disp_{uuid.uuid4().hex[:16]}"
    with begin_immediate(conn):
        cur = conn.execute("SELECT status FROM bills WHERE id = ?;", (bill_id,)).fetchone()
        if cur is None:
            raise ApiError(404, "bill_not_found", f"Bill {bill_id!r} not found")
        if str(cur["status"]) not in ("APPROVED", "PARTIALLY_PAID"):
            raise ApiError(
                409,
                "bill_not_disputable",
                f"Cannot dispute bill in status {cur['status']!r}",
            )
        conn.execute(
            """
            INSERT INTO bill_disputes (
                id, bill_id, bill_split_id, opened_by_resident_id, reason,
                status, created_at, updated_at
            ) VALUES (?, ?, NULL, ?, ?, 'OPEN', ?, ?);
            """,
            (dispute_id, bill_id, identity.resident_id, body.reason, now_iso, now_iso),
        )
        conn.execute(
            "UPDATE bills SET status = 'DISPUTED', updated_at = ? WHERE id = ?;",
            (now_iso, bill_id),
        )
        conn.execute(
            "UPDATE bill_splits SET status = 'DISPUTED', updated_at = ? WHERE bill_id = ? AND status = 'OPEN';",
            (now_iso, bill_id),
        )
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="bill.disputed",
                entity_type="bill",
                entity_id=bill_id,
                diff={
                    "dispute_id": dispute_id,
                    "reason": body.reason,
                    "proposed_principal_cents": body.proposed_principal_cents,
                },
                in_existing_transaction=True,
            )
    return _load_bill_detail(conn, bill_id)


@router.post("/api/v1/bills/{bill_id}/dispute/resolve")
def resolve_bill_dispute(
    bill_id: str,
    body: ResolveDisputeRequestDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        cur = conn.execute("SELECT * FROM bills WHERE id = ?;", (bill_id,)).fetchone()
        if cur is None:
            raise ApiError(404, "bill_not_found", f"Bill {bill_id!r} not found")
        if str(cur["status"]) != "DISPUTED":
            raise ApiError(409, "bill_not_disputed", "Bill is not currently in DISPUTED status")

        if body.resolution == "dismiss":
            conn.execute(
                """
                UPDATE bill_disputes
                   SET status = 'DISMISSED', resolution_note = ?,
                       resolved_by_resident_id = ?, resolved_at = ?, updated_at = ?
                 WHERE bill_id = ? AND status = 'OPEN';
                """,
                (body.memo, identity.resident_id, now_iso, now_iso, bill_id),
            )
            conn.execute(
                "UPDATE bills SET status = 'APPROVED', updated_at = ? WHERE id = ?;",
                (now_iso, bill_id),
            )
            conn.execute(
                """
                UPDATE bill_splits
                   SET status = CASE WHEN paid_cents >= share_cents THEN 'PAID'
                                     WHEN paid_cents > 0 THEN 'PARTIALLY_PAID'
                                     ELSE 'OPEN' END,
                       updated_at = ?
                 WHERE bill_id = ? AND status = 'DISPUTED';
                """,
                (now_iso, bill_id),
            )
            with contextlib.suppress(VaultLockedError):
                audit.log_event(
                    conn,
                    actor_ha_user_id=identity.ha_user_id,
                    actor_resident_id=identity.resident_id,
                    actor_display_name=identity.display_name,
                    auth_channel=identity.auth_channel,
                    action="bill.dispute_dismissed",
                    entity_type="bill",
                    entity_id=bill_id,
                    diff={"memo": body.memo},
                    in_existing_transaction=True,
                )
            return _load_bill_detail(conn, bill_id)

        # amend_and_repost: create replacement bill, reverse original + post replacement atomically
        new_bill_id = f"bill_{uuid.uuid4().hex[:16]}"
        new_chg = (
            body.replacement_new_charges_cents
            if body.replacement_new_charges_cents is not None
            else int(cur["new_charges_cents"])
        )
        new_adj = (
            body.replacement_adjustments_credits_cents
            if body.replacement_adjustments_credits_cents is not None
            else int(cur["adjustments_credits_cents"])
        )
        new_total = (
            int(cur["previous_balance_cents"])
            - int(cur["payments_received_cents"])
            + new_chg
            + new_adj
        )

        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_id, ingested_email_id, primary_attachment_id,
                recurring_schedule_id, supersedes_bill_id, supersedes_invoice_number,
                schema_version, vendor_name, category, currency, base_currency,
                fx_numerator, fx_denominator, fx_source, fx_fee_cents,
                issue_date, due_date, period_start, period_end,
                new_charges_cents, previous_balance_cents, payments_received_cents,
                adjustments_credits_cents, personal_excluded_cents, tax_cents,
                total_amount_due_cents, tax_rate_bps, is_credit_note,
                meter_read_type, payment_method, paid_by_resident_id,
                extraction_tier, confidence_score, validation_status,
                status, split_strategy, vacancy_policy_applied,
                bpay_biller_code, bpay_crn, bpay_crn_type, bsb, account_number,
                payid_type, payid_value, iban, epc_qr_ref, qrr_ref,
                nmi, mirn_dpi, account_ref, invoice_number,
                usage_quantity, usage_unit, notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PASS', 'NEEDS_REVIEW', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                new_bill_id,
                cur["house_id"],
                cur["vendor_id"],
                cur["ingested_email_id"],
                cur["primary_attachment_id"],
                cur["recurring_schedule_id"],
                bill_id,
                cur["invoice_number"],
                cur["schema_version"],
                cur["vendor_name"],
                cur["category"],
                cur["currency"],
                cur["base_currency"],
                cur["fx_numerator"],
                cur["fx_denominator"],
                cur["fx_source"],
                cur["fx_fee_cents"],
                cur["issue_date"],
                cur["due_date"],
                cur["period_start"],
                cur["period_end"],
                new_chg,
                cur["previous_balance_cents"],
                cur["payments_received_cents"],
                new_adj,
                cur["personal_excluded_cents"],
                cur["tax_cents"],
                new_total,
                cur["tax_rate_bps"],
                1 if new_chg + new_adj < 0 else 0,
                cur["meter_read_type"],
                cur["payment_method"],
                cur["paid_by_resident_id"],
                cur["extraction_tier"],
                cur["confidence_score"],
                cur["split_strategy"],
                cur["vacancy_policy_applied"],
                cur["bpay_biller_code"],
                cur["bpay_crn"],
                cur["bpay_crn_type"],
                cur["bsb"],
                cur["account_number"],
                cur["payid_type"],
                cur["payid_value"],
                cur["iban"],
                cur["epc_qr_ref"],
                cur["qrr_ref"],
                cur["nmi"],
                cur["mirn_dpi"],
                cur["account_ref"],
                cur["invoice_number"],
                cur["usage_quantity"],
                cur["usage_unit"],
                body.memo,
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            """
            INSERT INTO bill_line_items (
                bill_id, line_order, description, charge_type, quantity, unit,
                amount_cents, gst_applicable, allocation_mode,
                assigned_resident_ids_json, split_rule_json
            )
            SELECT ?, line_order, description, charge_type, quantity, unit,
                   amount_cents, gst_applicable, allocation_mode,
                   assigned_resident_ids_json, split_rule_json
            FROM bill_line_items
            WHERE bill_id = ?
            ORDER BY line_order ASC, id ASC;
            """,
            (new_bill_id, bill_id),
        )
        conn.execute(
            """
            UPDATE bill_disputes
               SET status = 'RESOLVED_AMENDED', resolution_note = ?,
                   resolved_by_resident_id = ?, resolved_at = ?, updated_at = ?
             WHERE bill_id = ? AND status = 'OPEN';
            """,
            (body.memo, identity.resident_id, now_iso, now_iso, bill_id),
        )

        ledger = _get_ledger_service(registry)
        ledger.reverse_and_replace_bill(
            conn,
            bill_id,
            new_bill_id,
            identity.ha_user_id or identity.resident_id,
            identity.auth_channel,
            memo=body.memo,
            in_existing_transaction=True,
        )
        return _load_bill_detail(conn, new_bill_id)


@router.get("/api/v1/bills/{bill_id}/attachment")
def download_bill_attachment(
    bill_id: str,
    identity: CallerIdentity = Depends(require_any_resident),
    options: RuntimeOptions = Depends(get_runtime_options),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> Response:
    bill_row = conn.execute("SELECT * FROM bills WHERE id = ?;", (bill_id,)).fetchone()
    if bill_row is None:
        raise ApiError(404, "bill_not_found", f"Bill {bill_id!r} not found")
    _assert_bill_visible_to_caller(conn, identity, bill_row)

    att_id = bill_row["primary_attachment_id"]
    if not att_id:
        raise ApiError(404, "attachment_not_found", "Bill has no attached document")

    att = conn.execute("SELECT * FROM bill_attachments WHERE id = ?;", (str(att_id),)).fetchone()
    if att is None:
        raise ApiError(404, "attachment_not_found", "Attachment record not found")
    if att["purged_at"] is not None or not att["storage_rel_path"]:
        raise ApiError(
            410,
            "attachment_purged",
            "Raw bill attachment has been purged per raw_artifact_retention policy",
        )

    base_dir = options.resolved_attachments_dir.resolve()
    target = (base_dir / str(att["storage_rel_path"])).resolve()
    if not target.is_relative_to(base_dir) or not target.is_file():
        raise ApiError(404, "attachment_missing", "Attachment file missing from disk")

    with contextlib.suppress(VaultLockedError):
        audit.log_event(
            conn,
            actor_ha_user_id=identity.ha_user_id,
            actor_resident_id=identity.resident_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            action="attachment.viewed",
            entity_type="bill_attachment",
            entity_id=str(att_id),
            diff={"bill_id": bill_id},
        )
    return FileResponse(
        path=target,
        media_type=str(att["detected_mime_type"]),
        filename=str(att["filename"]),
    )


@router.post("/api/v1/bills/{bill_id}/comments", status_code=201)
def add_bill_comment(
    bill_id: str,
    body: AddBillCommentRequestDTO,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    comment_id = f"bc_{uuid.uuid4().hex[:16]}"
    with begin_immediate(conn):
        cur = conn.execute("SELECT id FROM bills WHERE id = ?;", (bill_id,)).fetchone()
        if cur is None:
            raise ApiError(404, "bill_not_found", f"Bill {bill_id!r} not found")
        conn.execute(
            """
            INSERT INTO bill_comments (id, bill_id, author_resident_id, body, created_at)
            VALUES (?, ?, ?, ?, ?);
            """,
            (comment_id, bill_id, identity.resident_id, body.body, now_iso),
        )
    return {
        "id": comment_id,
        "bill_id": bill_id,
        "author_resident_id": identity.resident_id,
        "body": body.body,
        "created_at": now_iso,
    }


def _row_to_schedule(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "vendor_id": row["vendor_id"],
        "title": str(row["title"]),
        "category": str(row["category"]),
        "cadence": str(row["cadence"]),
        "rrule": str(row["rrule"]),
        "next_run_date": str(row["next_run_date"]),
        "last_run_date": row["last_run_date"],
        "amount_cents": int(row["amount_cents"]),
        "currency": str(row["currency"]),
        "split_strategy": str(row["split_strategy"]),
        "split_rule": json.loads(str(row["split_rule_json"] or "{}")),
        "vacancy_policy": str(row["vacancy_policy"]),
        "payment_method": str(row["payment_method"]),
        "paid_by_resident_id": row["paid_by_resident_id"],
        "auto_post": bool(int(row["auto_post"])),
        "is_active": bool(int(row["is_active"])),
    }


@router.get("/api/v1/recurring-schedules")
def list_recurring_schedules(
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM recurring_schedules WHERE house_id = 'default' ORDER BY next_run_date ASC;"
    ).fetchall()
    return [_row_to_schedule(r) for r in rows]


@router.post("/api/v1/recurring-schedules", status_code=201)
def create_recurring_schedule(
    body: RecurringScheduleCreateDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    sched_id = f"rs_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO recurring_schedules (
                id, house_id, vendor_id, title, category, cadence, rrule,
                next_run_date, amount_cents, currency, split_strategy, split_rule_json,
                vacancy_policy, payment_method, paid_by_resident_id, auto_post,
                is_active, created_by_resident_id, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?);
            """,
            (
                sched_id,
                body.vendor_id,
                body.title,
                body.category,
                body.cadence,
                body.rrule,
                body.next_run_date,
                body.amount_cents,
                body.currency,
                body.split_strategy,
                json.dumps(body.split_rule),
                body.vacancy_policy,
                body.payment_method,
                body.paid_by_resident_id,
                1 if body.auto_post else 0,
                identity.resident_id,
                now_iso,
                now_iso,
            ),
        )
        row = conn.execute(
            "SELECT * FROM recurring_schedules WHERE id = ?;", (sched_id,)
        ).fetchone()
        assert row is not None
        return _row_to_schedule(row)


@router.patch("/api/v1/recurring-schedules/{schedule_id}")
def update_recurring_schedule(
    schedule_id: str,
    body: RecurringScheduleUpdateDTO,
    _identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    updates = body.model_dump(exclude_unset=True)
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        cur = conn.execute(
            "SELECT * FROM recurring_schedules WHERE id = ?;", (schedule_id,)
        ).fetchone()
        if cur is None:
            raise ApiError(404, "schedule_not_found", f"Schedule {schedule_id!r} not found")
        if updates:
            set_clauses = ["updated_at = ?"]
            params: list[Any] = [now_iso]
            for k, v in updates.items():
                if k == "split_rule":
                    set_clauses.append("split_rule_json = ?")
                    params.append(json.dumps(v or {}))
                elif isinstance(v, bool):
                    set_clauses.append(f"{k} = ?")
                    params.append(1 if v else 0)
                else:
                    set_clauses.append(f"{k} = ?")
                    params.append(v)
            params.append(schedule_id)
            conn.execute(
                f"UPDATE recurring_schedules SET {', '.join(set_clauses)} WHERE id = ?;",
                tuple(params),
            )
        updated = conn.execute(
            "SELECT * FROM recurring_schedules WHERE id = ?;", (schedule_id,)
        ).fetchone()
        assert updated is not None
        return _row_to_schedule(updated)


@router.delete("/api/v1/recurring-schedules/{schedule_id}", status_code=204)
def delete_recurring_schedule(
    schedule_id: str,
    _identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    with begin_immediate(conn):
        cur = conn.execute(
            "SELECT id FROM recurring_schedules WHERE id = ?;", (schedule_id,)
        ).fetchone()
        if cur is None:
            raise ApiError(404, "schedule_not_found", f"Schedule {schedule_id!r} not found")
        conn.execute("DELETE FROM recurring_schedules WHERE id = ?;", (schedule_id,))
    return Response(status_code=204)


@router.post("/api/v1/recurring-schedules/{schedule_id}/run-now", status_code=201)
def run_recurring_schedule_now(
    schedule_id: str,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    bill_id = f"bill_{uuid.uuid4().hex[:16]}"

    with begin_immediate(conn):
        sched = conn.execute(
            "SELECT * FROM recurring_schedules WHERE id = ?;", (schedule_id,)
        ).fetchone()
        if sched is None:
            raise ApiError(404, "schedule_not_found", f"Schedule {schedule_id!r} not found")

        run_date = str(sched["next_run_date"])
        next_date = advance_recurring_date(run_date, str(sched["cadence"]))
        period_end_dt = next_date - timedelta(days=1)
        if period_end_dt < date.fromisoformat(run_date):
            period_end_dt = date.fromisoformat(run_date)

        hs = conn.execute(
            "SELECT default_currency FROM house_settings WHERE house_id = ?;",
            (str(sched["house_id"]),),
        ).fetchone()
        base_currency = str(hs["default_currency"]) if hs else str(sched["currency"])

        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_id, recurring_schedule_id, vendor_name, category,
                currency, base_currency, fx_numerator, fx_denominator, fx_source, fx_fee_cents,
                issue_date, due_date, period_start, period_end,
                new_charges_cents, previous_balance_cents, payments_received_cents,
                adjustments_credits_cents, personal_excluded_cents, tax_cents,
                total_amount_due_cents, meter_read_type, payment_method, paid_by_resident_id,
                extraction_tier, confidence_score, validation_status, status,
                split_strategy, vacancy_policy_applied, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 1, 'same_currency', 0, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, ?, 'not_applicable', ?, ?, 'manual', 1.0, 'PASS', 'NEEDS_REVIEW', ?, ?, ?, ?);
            """,
            (
                bill_id,
                sched["house_id"],
                sched["vendor_id"],
                schedule_id,
                sched["title"],
                sched["category"],
                sched["currency"],
                base_currency,
                run_date,
                run_date,
                run_date,
                period_end_dt.isoformat(),
                sched["amount_cents"],
                sched["amount_cents"],
                sched["payment_method"],
                sched["paid_by_resident_id"],
                sched["split_strategy"],
                sched["vacancy_policy"],
                now_iso,
                now_iso,
            ),
        )

        conn.execute(
            """
            UPDATE recurring_schedules
               SET last_run_date = ?, next_run_date = ?, updated_at = ?
             WHERE id = ?;
            """,
            (run_date, next_date.isoformat(), now_iso, schedule_id),
        )

        if int(sched["auto_post"]) == 1:
            split_rule = json.loads(str(sched["split_rule_json"] or "{}"))
            ledger = _get_ledger_service(registry)
            try:
                ledger.post_bill_approval(
                    conn,
                    bill_id,
                    identity.ha_user_id or identity.resident_id,
                    identity.auth_channel,
                    split_strategy=sched["split_strategy"],
                    vacancy_policy=sched["vacancy_policy"],
                    paid_by_resident_id=sched["paid_by_resident_id"],
                    fixed_cents_by_resident=split_rule.get("fixed_cents_by_resident"),
                    bps_by_resident=split_rule.get("bps_by_resident"),
                    in_existing_transaction=True,
                )
            except (LedgerError, SplitValidationError) as exc:
                raise ApiError(422, "split_error", str(exc)) from exc

    return _load_bill_detail(conn, bill_id)
