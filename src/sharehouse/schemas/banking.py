"""Canonical BankTransactionEvent Pydantic v2 DTO enforcing Invariants I1-I8."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from sharehouse.schemas.common import (
    CurrencyCode,
    PositiveStrictInt64,
    StrictInt64,
    UtcDateTimeStr,
    UuidStr,
)

BankSourceAdapter = Literal[
    "up_api",
    "banksync",
    "redbark",
    "pocketsmith",
    "simplefin",
    "ofx_import",
    "csv_import",
    "pdf_import",
    "email_alert",
    "android_notification",
    "ios_shortcut",
]
BankTrustLevel = Literal[
    "authoritative_api",
    "authoritative_file",
    "verified_dkim_email",
    "tentative_push",
    "unverified_quarantine",
]
BankStatus = Literal["HELD", "PENDING_TENTATIVE", "SETTLED", "DELETED"]
BankDirection = Literal["credit", "debit"]
PaymentRail = Literal[
    "npp_osko",
    "payid",
    "bpay",
    "becs_direct_debit",
    "payto",
    "card",
    "internal",
    "unknown",
]
VisibilityScope = Literal["PRIVATE_QUARANTINE", "SHARED_HOUSE"]

_API_ADAPTERS = frozenset({"up_api", "banksync", "redbark", "pocketsmith", "simplefin"})
_FILE_ADAPTERS = frozenset({"ofx_import", "csv_import", "pdf_import"})
_EMAIL_ADAPTERS = frozenset({"email_alert"})
_PUSH_ADAPTERS = frozenset({"android_notification", "ios_shortcut"})


class EmailAuthTelemetry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sender_domain: str = Field(min_length=1, max_length=253, pattern=r"\S")
    spf: Literal["pass", "fail", "softfail", "neutral", "none", "temperror", "permerror"]
    dkim: Literal["pass", "fail", "none", "temperror", "permerror"]
    dmarc: Literal["pass", "fail", "none", "bestguesspass"]
    dkim_domain: str | None = Field(default=None, max_length=253)
    message_id: str | None = Field(default=None, max_length=512)


class BankTransactionEvent(BaseModel):
    """Canonical unified bank transaction bus DTO (specs/bank-transaction-event.schema.json)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(default="1.0.0", pattern=r"^1\.[0-9]+(\.[0-9]+)?$")
    event_id: UuidStr
    external_tx_id: str | None = Field(min_length=1, max_length=255)
    dedup_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_adapter: BankSourceAdapter
    trust_level: BankTrustLevel
    status: BankStatus
    account_id: str = Field(min_length=1, max_length=128)
    direction: BankDirection
    amount_cents: PositiveStrictInt64
    currency: CurrencyCode
    occurred_at: UtcDateTimeStr
    settled_at: UtcDateTimeStr | None
    running_balance_cents: StrictInt64 | None
    counterparty_name: str | None = Field(max_length=256)
    description: str = Field(max_length=1024)
    payment_rail: PaymentRail
    bpay_biller_code: str | None = Field(pattern=r"^[0-9]{3,10}$")
    bpay_crn: str | None = Field(pattern=r"^[0-9]{2,20}$")
    osko_reference: str | None = Field(max_length=280)
    visibility_scope: VisibilityScope = "PRIVATE_QUARANTINE"

    payid_hint: str | None = Field(default=None, max_length=254)
    raw_text: str | None = Field(default=None, max_length=2048)
    occurrence_index: StrictInt = Field(default=0, ge=0, le=100000)
    email_auth: EmailAuthTelemetry | None = None
    upgraded_from_event_id: UuidStr | None = None
    source_metadata: dict[str, Any] | None = None

    @field_validator("source_metadata")
    @classmethod
    def _validate_source_metadata_props(
        cls,
        value: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if value is not None and len(value) > 32:
            raise ValueError("source_metadata cannot exceed 32 properties")
        return value

    @model_validator(mode="after")
    def _validate_invariants_i1_to_i8(self) -> BankTransactionEvent:
        # I1: unverified_quarantine locked to PRIVATE_QUARANTINE and HELD/PENDING_TENTATIVE
        if self.trust_level == "unverified_quarantine" and (
            self.visibility_scope != "PRIVATE_QUARANTINE"
            or self.status not in {"PENDING_TENTATIVE", "HELD"}
        ):
            raise ValueError(
                "I1 violation: unverified_quarantine must have visibility_scope=PRIVATE_QUARANTINE "
                "and status in (PENDING_TENTATIVE, HELD)"
            )

        # I2a: tentative_push locked to PRIVATE_QUARANTINE and HELD/PENDING_TENTATIVE
        if self.trust_level == "tentative_push" and (
            self.visibility_scope != "PRIVATE_QUARANTINE"
            or self.status not in {"PENDING_TENTATIVE", "HELD"}
        ):
            raise ValueError(
                "I2a violation: tentative_push must have visibility_scope=PRIVATE_QUARANTINE "
                "and status in (PENDING_TENTATIVE, HELD)"
            )

        # I2b: verified_dkim_email cannot self-certify SETTLED/DELETED
        if self.trust_level == "verified_dkim_email" and self.status not in {
            "PENDING_TENTATIVE",
            "HELD",
        }:
            raise ValueError(
                "I2b violation: verified_dkim_email must have status in (PENDING_TENTATIVE, HELD)"
            )

        # I3: HELD / PENDING_TENTATIVE requires settled_at is None
        if self.status in {"HELD", "PENDING_TENTATIVE"} and self.settled_at is not None:
            raise ValueError("I3 violation: HELD/PENDING_TENTATIVE requires settled_at=None")

        # I4-I7: source_adapter <-> trust_level compatibility
        if self.source_adapter in _API_ADAPTERS and self.trust_level not in {
            "authoritative_api",
            "unverified_quarantine",
        }:
            raise ValueError(
                f"I4 violation: {self.source_adapter} incompatible with {self.trust_level}"
            )
        if self.source_adapter in _FILE_ADAPTERS and self.trust_level not in {
            "authoritative_file",
            "unverified_quarantine",
        }:
            raise ValueError(
                f"I5 violation: {self.source_adapter} incompatible with {self.trust_level}"
            )
        if self.source_adapter in _EMAIL_ADAPTERS and self.trust_level not in {
            "verified_dkim_email",
            "unverified_quarantine",
        }:
            raise ValueError(
                f"I6 violation: {self.source_adapter} incompatible with {self.trust_level}"
            )
        if self.source_adapter in _PUSH_ADAPTERS and self.trust_level not in {
            "tentative_push",
            "unverified_quarantine",
        }:
            raise ValueError(
                f"I7 violation: {self.source_adapter} incompatible with {self.trust_level}"
            )

        # I8: verified_dkim_email with email_auth requires spf/dkim/dmarc == pass
        if (
            self.trust_level == "verified_dkim_email"
            and self.email_auth is not None
            and (
                self.email_auth.spf != "pass"
                or self.email_auth.dkim != "pass"
                or self.email_auth.dmarc != "pass"
            )
        ):
            raise ValueError(
                "I8 violation: verified_dkim_email with email_auth requires spf/dkim/dmarc='pass'"
            )

        return self
