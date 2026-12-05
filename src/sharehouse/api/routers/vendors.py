"""Vendor profiles & opt-in auto-approve configuration router (/api/v1/vendors*)."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    require_admin,
    require_member_or_admin,
)
from sharehouse.db.engine import begin_immediate
from sharehouse.schemas.bills import BpayCrnType
from sharehouse.schemas.common import (
    BillCategory,
    CurrencyCode,
    ExtractionTier,
    PaymentMethod,
)
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import CallerIdentity
from sharehouse.security.vault import VaultLockedError

router = APIRouter(tags=["Email"])

GstModeType = Literal["gst_inclusive_10pct", "gst_free_0pct", "vat_other", "none"]


class VendorProfileDTO(BaseModel):
    id: str
    vendor_slug: str
    vendor_name: str
    category: BillCategory
    default_currency: CurrencyCode
    bpay_biller_code: str | None = Field(default=None, pattern=r"^\d{3,10}$")
    bpay_crn_type: BpayCrnType | None = None
    expected_bpay_crn: str | None = Field(default=None, pattern=r"^\d{2,20}$")
    sender_domains: list[str] = Field(default_factory=list)
    dkim_domains: list[str] = Field(default_factory=list)
    bank_biller_aliases: list[str] = Field(default_factory=list)
    default_payment_method: PaymentMethod
    default_paid_by_resident_id: str | None = None
    default_split_rule: dict[str, Any] = Field(default_factory=lambda: {"strategy": "equal"})
    auto_approve_enabled: bool
    auto_approve_threshold: float = Field(ge=0.0, le=1.0)
    pdf_password_vault_secret_id: str | None = None
    template_id: str | None = None


class VendorProfileCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vendor_slug: str = Field(min_length=1, max_length=100)
    vendor_name: str = Field(min_length=1, max_length=200)
    category: BillCategory
    default_currency: CurrencyCode = "AUD"
    country_code: str = Field(default="AU", min_length=2, max_length=2, pattern=r"^[A-Z]{2}$")
    gst_mode: GstModeType = "gst_inclusive_10pct"
    default_tax_rate_bps: int = Field(default=1000, ge=0, le=10000)
    template_id: str | None = None
    bpay_biller_code: str | None = Field(default=None, pattern=r"^\d{3,10}$")
    bpay_crn_type: BpayCrnType | None = None
    expected_bpay_crn: str | None = Field(default=None, pattern=r"^\d{2,20}$")
    expected_nmi: str | None = None
    expected_mirn_dpi: str | None = None
    expected_account_ref: str | None = None
    sender_domains: list[str] = Field(default_factory=list)
    dkim_domains: list[str] = Field(default_factory=list)
    bank_biller_aliases: list[str] = Field(default_factory=list)
    default_payment_method: PaymentMethod = "manual"
    default_paid_by_resident_id: str | None = None
    default_split_rule: dict[str, Any] = Field(default_factory=lambda: {"strategy": "equal"})
    pdf_password_vault_secret_id: str | None = None


class VendorProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vendor_name: str | None = Field(default=None, min_length=1, max_length=200)
    category: BillCategory | None = None
    default_currency: CurrencyCode | None = None
    country_code: str | None = Field(
        default=None, min_length=2, max_length=2, pattern=r"^[A-Z]{2}$"
    )
    gst_mode: GstModeType | None = None
    default_tax_rate_bps: int | None = Field(default=None, ge=0, le=10000)
    template_id: str | None = None
    bpay_biller_code: str | None = Field(default=None, pattern=r"^\d{3,10}$")
    bpay_crn_type: BpayCrnType | None = None
    expected_bpay_crn: str | None = Field(default=None, pattern=r"^\d{2,20}$")
    expected_nmi: str | None = None
    expected_mirn_dpi: str | None = None
    expected_account_ref: str | None = None
    sender_domains: list[str] | None = None
    dkim_domains: list[str] | None = None
    bank_biller_aliases: list[str] | None = None
    default_payment_method: PaymentMethod | None = None
    default_paid_by_resident_id: str | None = None
    default_split_rule: dict[str, Any] | None = None
    pdf_password_vault_secret_id: str | None = None
    auto_approve_enabled: bool | None = None
    auto_approve_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    auto_approve_tiers: list[ExtractionTier] | None = None
    is_active: bool | None = None


def _parse_json_obj(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {"strategy": "equal"}
    val = json.loads(raw)
    return val if isinstance(val, dict) else {"strategy": "equal"}


def _parse_json_str_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    val = json.loads(raw)
    return [str(x) for x in val] if isinstance(val, list) else []


def _row_to_vendor_dto(row: sqlite3.Row) -> VendorProfileDTO:
    return VendorProfileDTO(
        id=str(row["id"]),
        vendor_slug=str(row["vendor_slug"]),
        vendor_name=str(row["vendor_name"]),
        category=row["category"],
        default_currency=row["default_currency"],
        bpay_biller_code=row["bpay_biller_code"],
        bpay_crn_type=row["bpay_crn_type"],
        expected_bpay_crn=row["expected_bpay_crn"],
        sender_domains=_parse_json_str_list(row["sender_domains_json"]),
        dkim_domains=_parse_json_str_list(row["dkim_domains_json"]),
        bank_biller_aliases=_parse_json_str_list(row["bank_biller_aliases_json"]),
        default_payment_method=row["default_payment_method"],
        default_paid_by_resident_id=row["default_paid_by_resident_id"],
        default_split_rule=_parse_json_obj(row["default_split_rule_json"]),
        auto_approve_enabled=bool(int(row["auto_approve_enabled"])),
        auto_approve_threshold=float(row["auto_approve_threshold"]),
        pdf_password_vault_secret_id=row["pdf_password_vault_secret_id"],
        template_id=row["template_id"],
    )


@router.get("/api/v1/vendors", response_model=list[VendorProfileDTO])
def list_vendors(
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[VendorProfileDTO]:
    rows = conn.execute(
        "SELECT * FROM vendor_profiles WHERE is_active = 1 ORDER BY vendor_name ASC;"
    ).fetchall()
    return [_row_to_vendor_dto(r) for r in rows]


@router.post("/api/v1/vendors", response_model=VendorProfileDTO, status_code=201)
def create_vendor(
    body: VendorProfileCreate,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> VendorProfileDTO:
    existing = conn.execute(
        "SELECT id FROM vendor_profiles WHERE house_id = 'default' AND vendor_slug = ?;",
        (body.vendor_slug,),
    ).fetchone()
    if existing is not None:
        raise ApiError(
            400,
            "duplicate_vendor_slug",
            f"Vendor slug {body.vendor_slug!r} already exists",
        )

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    vendor_id = f"ven_{uuid.uuid4().hex[:16]}"
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO vendor_profiles (
                id, house_id, vendor_slug, vendor_name, category,
                default_currency, country_code, gst_mode, default_tax_rate_bps,
                template_id, sender_domains_json, dkim_domains_json,
                bpay_biller_code, bpay_crn_type, expected_bpay_crn, bank_biller_aliases_json,
                expected_nmi, expected_mirn_dpi, expected_account_ref,
                default_payment_method, default_paid_by_resident_id, default_split_rule_json,
                auto_approve_enabled, auto_approve_threshold, auto_approve_tiers_json,
                prior_approved_bills_count, pdf_password_vault_secret_id, is_active,
                created_at, updated_at
            ) VALUES (
                ?, 'default', ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?,
                0, 0.95, '["qr_deterministic","template"]',
                0, ?, 1,
                ?, ?
            );
            """,
            (
                vendor_id,
                body.vendor_slug,
                body.vendor_name,
                body.category,
                body.default_currency,
                body.country_code,
                body.gst_mode,
                body.default_tax_rate_bps,
                body.template_id,
                json.dumps(body.sender_domains),
                json.dumps(body.dkim_domains),
                body.bpay_biller_code,
                body.bpay_crn_type,
                body.expected_bpay_crn,
                json.dumps(body.bank_biller_aliases),
                body.expected_nmi,
                body.expected_mirn_dpi,
                body.expected_account_ref,
                body.default_payment_method,
                body.default_paid_by_resident_id,
                json.dumps(body.default_split_rule),
                body.pdf_password_vault_secret_id,
                now_iso,
                now_iso,
            ),
        )
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="vendor.created",
                entity_type="vendor_profile",
                entity_id=vendor_id,
                diff={"vendor_slug": body.vendor_slug, "category": body.category},
                in_existing_transaction=True,
            )

    row = conn.execute("SELECT * FROM vendor_profiles WHERE id = ?;", (vendor_id,)).fetchone()
    assert row is not None
    return _row_to_vendor_dto(row)


@router.patch("/api/v1/vendors/{vendor_id}", response_model=VendorProfileDTO)
def update_vendor(
    vendor_id: str,
    body: VendorProfileUpdate,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> VendorProfileDTO:
    row = conn.execute("SELECT * FROM vendor_profiles WHERE id = ?;", (vendor_id,)).fetchone()
    if row is None:
        raise ApiError(404, "vendor_not_found", f"Vendor {vendor_id!r} not found")

    updates = body.model_dump(exclude_unset=True)
    if updates.get("auto_approve_enabled") is True and int(row["prior_approved_bills_count"]) < 1:
        # Also allow if at least 1 human-approved bill exists in bills table
        cnt_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM bills
            WHERE vendor_id = ? AND status IN ('APPROVED', 'PARTIALLY_PAID', 'PAID');
            """,
            (vendor_id,),
        ).fetchone()
        if cnt_row is None or int(cnt_row["cnt"]) < 1:
            raise ApiError(
                400,
                "auto_approve_requires_prior_bill",
                "Enabling auto_approve_enabled requires at least 1 prior human-approved bill",
            )

    if not updates:
        return _row_to_vendor_dto(row)

    json_cols = {
        "sender_domains": "sender_domains_json",
        "dkim_domains": "dkim_domains_json",
        "bank_biller_aliases": "bank_biller_aliases_json",
        "default_split_rule": "default_split_rule_json",
        "auto_approve_tiers": "auto_approve_tiers_json",
    }
    bool_cols = {"auto_approve_enabled", "is_active"}

    clauses: list[str] = []
    params: list[Any] = []
    for key, val in updates.items():
        if key in json_cols:
            clauses.append(f"{json_cols[key]} = ?")
            params.append(json.dumps(val))
        elif key in bool_cols:
            clauses.append(f"{key} = ?")
            params.append(1 if val else 0)
        else:
            clauses.append(f"{key} = ?")
            params.append(val)

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    clauses.append("updated_at = ?")
    params.append(now_iso)
    params.append(vendor_id)

    with begin_immediate(conn):
        conn.execute(
            f"UPDATE vendor_profiles SET {', '.join(clauses)} WHERE id = ?;",
            tuple(params),
        )
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="vendor.updated",
                entity_type="vendor_profile",
                entity_id=vendor_id,
                diff=updates,
                in_existing_transaction=True,
            )

    updated = conn.execute("SELECT * FROM vendor_profiles WHERE id = ?;", (vendor_id,)).fetchone()
    assert updated is not None
    return _row_to_vendor_dto(updated)
