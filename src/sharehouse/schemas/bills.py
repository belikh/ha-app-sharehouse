"""Canonical ExtractedBill Pydantic v2 DTO enforcing specs/bill-extraction.schema.json."""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from sharehouse.schemas.common import (
    BillCategory,
    CurrencyCode,
    ExtractionTier,
    IsoDateStr,
    MeterReadType,
    NonNegativeStrictInt64,
    PaymentMethod,
    StrictInt64,
    ValidationStatus,
)

BpayCrnType = Literal["fixed", "variable"]
PayIdType = Literal["email", "phone", "abn", "org_id"]
UsageUnit = Literal["kWh", "MJ", "kL", "L", "GB"]
LineChargeType = Literal[
    "supply_charge",
    "usage_charge",
    "solar_feed_in",
    "discount",
    "rebate",
    "fee",
    "tax",
    "other",
]
LineAllocationMode = Literal["house_split", "subset_split", "personal_excluded"]
AnomalyCode = Literal[
    "ARREARS_CARRIED_OVER",
    "PAYMENT_NOT_CREDITED",
    "AMOUNT_SPIKE",
    "AMOUNT_DROP",
    "ESTIMATED_METER_READ",
    "VARIABLE_CRN_CHANGED",
    "ACCOUNTING_INVARIANT_MISMATCH",
    "TAX_RATE_MISMATCH",
    "AMENDED_BILL_DETECTED",
    "OVERLAPPING_PERIOD",
    "ZERO_OR_CREDIT_BILL",
    "MISSING_PERIOD_DATES",
    "DATE_CHRONOLOGY_ERROR",
    "OCR_LOW_CONFIDENCE",
]
AnomalySeverity = Literal["info", "warn", "error"]


def _check_finite_number(value: float, field_name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be a boolean")
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be finite")
    return value


class PaymentRefs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bpay_biller_code: str | None = Field(default=None, pattern=r"^\d{3,10}$")
    bpay_crn: str | None = Field(default=None, pattern=r"^\d{2,20}$")
    bpay_crn_type: BpayCrnType | None = None
    bsb: str | None = Field(default=None, pattern=r"^\d{3}-?\d{3}$")
    account_number: str | None = Field(default=None, pattern=r"^\d{4,16}$")
    payid_type: PayIdType | None = None
    payid_value: str | None = Field(default=None, min_length=3, max_length=256)
    iban: str | None = Field(default=None, pattern=r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$")
    epc_qr_ref: str | None = Field(default=None, min_length=1, max_length=140)
    qrr_ref: str | None = Field(default=None, pattern=r"^\d{27}$")

    @model_validator(mode="after")
    def _validate_allof_codependencies(self) -> PaymentRefs:
        if self.bpay_crn is not None and (
            self.bpay_crn_type is None or self.bpay_biller_code is None
        ):
            raise ValueError("bpay_crn requires both bpay_crn_type and bpay_biller_code")
        if self.bpay_crn_type is not None and (
            self.bpay_crn is None or self.bpay_biller_code is None
        ):
            raise ValueError("bpay_crn_type requires both bpay_crn and bpay_biller_code")
        if (self.payid_type is None) != (self.payid_value is None):
            raise ValueError("payid_type and payid_value must both be provided or both null")
        if self.bsb is not None and self.account_number is None:
            raise ValueError("bsb requires account_number")
        return self


class UtilityIdentifiers(BaseModel):
    model_config = ConfigDict(extra="forbid")

    nmi: str | None = Field(default=None, pattern=r"^[A-Z0-9]{10,11}$")
    mirn_dpi: str | None = Field(default=None, pattern=r"^[A-Z0-9]{10,11}$")
    account_ref: str | None = Field(default=None, min_length=1, max_length=64)
    invoice_number: str | None = Field(default=None, min_length=1, max_length=64)


class UsageReading(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quantity: float = Field(ge=0.0)
    unit: UsageUnit

    @field_validator("quantity")
    @classmethod
    def _validate_quantity(cls, value: float) -> float:
        return _check_finite_number(value, "usage.quantity")


class BillLineItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=300)
    charge_type: LineChargeType
    quantity: float | None = Field(default=None, ge=0.0)
    unit: str | None = Field(default=None, max_length=32)
    amount_cents: StrictInt64
    gst_applicable: bool | None = None
    allocation_mode: LineAllocationMode | None = "house_split"
    assigned_resident_ids: list[str] | None = None
    split_rule: dict[str, Any] | None = None

    @field_validator("quantity")
    @classmethod
    def _validate_quantity(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return _check_finite_number(value, "line_item.quantity")

    @field_validator("assigned_resident_ids")
    @classmethod
    def _validate_resident_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        for item in value:
            if not item:
                raise ValueError("assigned_resident_ids entries must be non-empty")
        return value

    @model_validator(mode="after")
    def _validate_subset_split(self) -> BillLineItem:
        if self.allocation_mode == "subset_split" and (
            not self.assigned_resident_ids or len(self.assigned_resident_ids) < 1
        ):
            raise ValueError(
                "allocation_mode='subset_split' requires non-empty assigned_resident_ids"
            )
        return self


class BillAnomaly(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: AnomalyCode
    severity: AnomalySeverity
    message: str = Field(min_length=1, max_length=500)


class BillSourceMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email_message_id: str | None = Field(default=None, max_length=512)
    attachment_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    template_id: str | None = Field(default=None, max_length=128)
    ocr_engine: Literal["none", "tesseract", "rapidocr"] | None = None
    qr_format: Literal["none", "epc_qr", "swiss_qr_bill"] | None = None
    pii_redacted: bool | None = None


class FxMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_currency: CurrencyCode | None = None
    fx_numerator: StrictInt | None = Field(default=None, ge=1)
    fx_denominator: StrictInt | None = Field(default=None, ge=1)
    fx_source: (
        Literal["rba_reference", "card_settlement", "manual_override", "same_currency"] | None
    ) = None
    fx_fee_cents: NonNegativeStrictInt64 | None = None


class ExtractedBill(BaseModel):
    """Canonical structured bill extraction DTO (specs/bill-extraction.schema.json)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(pattern=r"^\d+\.\d+(\.\d+)?$")
    vendor_name: str = Field(min_length=1, max_length=200)
    category: BillCategory
    currency: CurrencyCode
    issue_date: IsoDateStr
    due_date: IsoDateStr | None
    period_start: IsoDateStr | None
    period_end: IsoDateStr | None

    new_charges_cents: StrictInt64
    previous_balance_cents: StrictInt64
    payments_received_cents: NonNegativeStrictInt64
    adjustments_credits_cents: StrictInt64
    tax_cents: NonNegativeStrictInt64
    total_amount_due_cents: StrictInt64

    meter_read_type: MeterReadType
    payment_method: PaymentMethod
    extraction_tier: ExtractionTier
    confidence_score: float = Field(ge=0.0, le=1.0)
    validation_status: ValidationStatus
    payment_refs: PaymentRefs

    utility_identifiers: UtilityIdentifiers | None = None
    usage: UsageReading | None = None
    line_items: list[BillLineItem] | None = None
    anomalies: list[BillAnomaly] | None = None
    supersedes_invoice_number: str | None = Field(default=None, min_length=1, max_length=64)
    is_credit_note: bool = False
    tax_rate_bps: StrictInt | None = Field(default=None, ge=0, le=10000)
    field_confidences: dict[str, float] | None = None
    source_metadata: BillSourceMetadata | None = None
    fx_metadata: FxMetadata | None = None
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("confidence_score")
    @classmethod
    def _validate_confidence(cls, value: float) -> float:
        return _check_finite_number(value, "confidence_score")

    @field_validator("field_confidences")
    @classmethod
    def _validate_field_confidences(cls, value: dict[str, float] | None) -> dict[str, float] | None:
        if value is None:
            return None
        for k, score in value.items():
            _check_finite_number(score, f"field_confidences[{k}]")
            if score < 0.0 or score > 1.0:
                raise ValueError(f"field_confidences[{k}] must be in [0.0, 1.0]")
        return value
