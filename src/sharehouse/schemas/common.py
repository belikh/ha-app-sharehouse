"""Shared primitive types, enums, and M1 API DTOs matching specs/openapi.yaml."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt

INT64_MIN = -9_223_372_036_854_775_808
INT64_MAX = 9_223_372_036_854_775_807

_ISO_DATE_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
_UTC_DATETIME_RE = re.compile(
    r"^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])[Tt]"
    r"([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,9})?([Zz]|[+-]00:00)$"
)
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def _validate_iso_date(value: str) -> str:
    if not _ISO_DATE_RE.fullmatch(value):
        raise ValueError(f"Invalid ISO-8601 calendar date: {value!r}")
    date.fromisoformat(value)
    return value


def _validate_utc_datetime(value: str) -> str:
    if not _UTC_DATETIME_RE.fullmatch(value):
        raise ValueError(f"Invalid UTC RFC-3339 timestamp: {value!r}")
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    # Truncate fractional seconds > 6 digits for Python datetime.fromisoformat if needed
    if "." in normalized:
        head, tail = normalized.split(".", 1)
        frac, tz = (tail[:-6], tail[-6:]) if tail[-6:][0] in "+-" else (tail, "")
        normalized = f"{head}.{frac[:6]}{tz}"
    datetime.fromisoformat(normalized)
    return value


def _validate_uuid(value: str) -> str:
    if not _UUID_RE.fullmatch(value):
        raise ValueError(f"Invalid UUID string: {value!r}")
    return value


def _validate_currency(value: str) -> str:
    if not _CURRENCY_RE.fullmatch(value):
        raise ValueError(f"Invalid ISO-4217 currency code: {value!r}")
    return value


StrictInt64 = Annotated[StrictInt, Field(ge=INT64_MIN, le=INT64_MAX)]
NonNegativeStrictInt64 = Annotated[StrictInt, Field(ge=0, le=INT64_MAX)]
PositiveStrictInt64 = Annotated[StrictInt, Field(ge=1, le=INT64_MAX)]

IsoDateStr = Annotated[str, AfterValidator(_validate_iso_date)]
UtcDateTimeStr = Annotated[str, AfterValidator(_validate_utc_datetime)]
UuidStr = Annotated[str, AfterValidator(_validate_uuid)]
CurrencyCode = Annotated[str, Field(min_length=3, max_length=3), AfterValidator(_validate_currency)]

RbacRole = Literal["admin", "member", "guest", "former_tenant"]
AuditAuthChannel = Literal[
    "ingress",
    "external_portal",
    "actionable_notification",
    "webhook",
    "mqtt",
    "system_scheduler",
]
VacancyPolicy = Literal["absorb_by_active", "charge_house_fund", "charge_landlord"]
VaultCategory = Literal[
    "email_imap",
    "email_oauth",
    "bank_up",
    "bank_cdr",
    "webhook_hmac",
    "llm_api",
    "pdf_password",
    "portal_signing",
    "audit_signing",
    "core_integration",
]
SplitStrategy = Literal[
    "equal",
    "room_weight",
    "fixed_plus_remainder",
    "percentage_bps",
    "hybrid_supply_plus_usage",
    "ha_submeter_kwh",
    "itemized_lines",
]
SettlementMode = Literal["house_pool", "peer_to_peer"]
BillCategory = Literal[
    "electricity",
    "gas",
    "water",
    "internet",
    "rent",
    "council_rates",
    "insurance",
    "streaming",
    "consumables",
    "other",
]
BillStatus = Literal[
    "DRAFT",
    "NEEDS_REVIEW",
    "REJECTED",
    "APPROVED",
    "PAID_ZERO",
    "DISPUTED",
    "VOIDED_AMENDED",
    "PARTIALLY_PAID",
    "PAID",
]
ExtractionTier = Literal["template", "qr_deterministic", "local_llm", "cloud_llm", "manual"]
ValidationStatus = Literal["PASS", "WARN", "FAIL"]
MeterReadType = Literal["actual", "estimated", "not_applicable"]
PaymentMethod = Literal["manual", "autopay", "direct_debit", "payto"]
BackupMode = Literal["cold", "hot"]
RetentionWindow = Literal["0d", "90d", "1y", "7y"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErrorResponse(BaseModel):
    error_code: str
    message: str
    details: dict[str, Any] | list[Any] | None = None
    request_id: str


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"


class SystemInfoResponse(BaseModel):
    version: str
    slug: Literal["sharehouse"] = "sharehouse"
    default_currency: CurrencyCode
    timezone: str
    backup_mode: BackupMode
    raw_artifact_retention: RetentionWindow
    mqtt_connected: bool
    vault_locked: bool
    external_portal_enabled: bool


class AuthMeResponse(BaseModel):
    resident_id: str
    display_name: str
    role: RbacRole
    ha_user_id: str | None = None
    auth_channel: AuditAuthChannel
    expires_at: UtcDateTimeStr | None = None
    is_active: bool
    pending_confirmations_count: int = Field(ge=0)
    csrf_token: str | None = None


class PendingActionOption(BaseModel):
    action: str
    title: str


class PendingActionItem(BaseModel):
    id: str
    resident_id: str
    domain: Literal["BILL", "PAY", "PAYMENT", "CHORE", "SETTLE", "CDR", "BANK", "PRIVACY"]
    entity_id: str
    entity_version: int = Field(ge=1)
    notification_tag: str
    title: str
    message: str
    actions: list[PendingActionOption]
    status: Literal["PENDING", "RESOLVED", "EXPIRED", "DISMISSED"]
    resolved_action_id: str | None = None
    resolved_at: UtcDateTimeStr | None = None
    created_at: UtcDateTimeStr


class ResolvePendingActionRequest(BaseModel):
    resolution: Literal["confirm", "dismiss"]
    selected_action_id: str | None = None
    note: str | None = Field(default=None, max_length=500)


class BootstrapRequest(BaseModel):
    house_name: str = Field(min_length=1, max_length=200)
    default_currency: CurrencyCode
    timezone: str
    vacancy_policy: VacancyPolicy


class CreateInviteRequest(BaseModel):
    resident_id: str
    role: RbacRole
    invite_type: Literal["onboarding_invite", "magic_link", "kiosk_token"] = "onboarding_invite"
    ttl_hours: int = Field(default=72, ge=1, le=720)
    guest_expires_at: UtcDateTimeStr | None = None


class InviteResponse(BaseModel):
    invite_id: str
    resident_id: str
    role: RbacRole
    token: str
    claim_url: str
    expires_at: UtcDateTimeStr


class ClaimInviteRequest(BaseModel):
    token: str = Field(min_length=32)
    password: str | None = Field(default=None, min_length=12)
    webauthn_attestation: dict[str, Any] | None = None


class PortalLoginRequest(BaseModel):
    auth_method: Literal["password", "passkey", "ha_auth_api"]
    email: str | None = None
    username: str | None = None
    password: str | None = None
    webauthn_assertion: dict[str, Any] | None = None


class PasskeyOptionsRequest(BaseModel):
    flow: Literal["register", "authenticate"]
    email: str | None = None


class PasskeyOptionsResponse(BaseModel):
    challenge: str
    rp_id: str
    timeout_ms: int
    options_json: dict[str, Any] = Field(default_factory=dict)


class MagicLinkRequest(BaseModel):
    email: str


class MagicLinkVerifyRequest(BaseModel):
    token: str = Field(min_length=32)


class VaultSecretMetadata(BaseModel):
    id: str
    category: VaultCategory
    label: str
    masked_hint: str
    has_secret: Literal[True] = True
    key_version: int = Field(ge=1)
    expires_at: UtcDateTimeStr | None = None
    updated_at: UtcDateTimeStr


class VaultSecretCreate(BaseModel):
    category: VaultCategory
    label: str = Field(min_length=1, max_length=160)
    plaintext_value: str = Field(min_length=1)
    expires_at: UtcDateTimeStr | None = None


class VaultSecretRotate(BaseModel):
    plaintext_value: str = Field(min_length=1)
    expires_at: UtcDateTimeStr | None = None


class VaultUnlockRequest(BaseModel):
    passphrase: str = Field(min_length=12)


class AuditEventDTO(BaseModel):
    id: StrictInt64
    timestamp_utc: UtcDateTimeStr
    actor_ha_user_id: str | None = None
    actor_resident_id: str | None = None
    actor_display_name: str
    auth_channel: AuditAuthChannel
    action: str
    entity_type: str
    entity_id: str
    diff_json: str
    prev_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    event_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class AuditEventListResponse(BaseModel):
    total: int = Field(ge=0)
    items: list[AuditEventDTO]


class AuditVerifyResponse(BaseModel):
    valid: bool
    checked_rows: int = Field(ge=0)
    head_hash: str
    first_broken_id: StrictInt64 | None = None
