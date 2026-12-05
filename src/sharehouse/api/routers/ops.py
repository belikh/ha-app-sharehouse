"""Household operations, chores, consumables, maintenance, governance, calendar/.ics & assets routers."""

from __future__ import annotations

import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, Header, Query, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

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
from sharehouse.ops import assets as assets_svc
from sharehouse.ops import calendar_ics as cal_svc
from sharehouse.ops import chores as chores_svc
from sharehouse.ops import consumables as cons_svc
from sharehouse.ops import governance as gov_svc
from sharehouse.ops import maintenance as maint_svc
from sharehouse.schemas.common import (
    CurrencyCode,
    IsoDateStr,
    NonNegativeStrictInt64,
    UtcDateTimeStr,
)
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import CallerIdentity

router = APIRouter(tags=["Ops"])


def _require_non_kiosk_member(identity: CallerIdentity) -> None:
    if identity.token_scope == "kiosk":
        raise ApiError(403, "kiosk_scope_forbidden", "Kiosk token cannot perform this operation")
    if identity.role not in {"admin", "member"}:
        raise ApiError(403, "forbidden_role", f"Role {identity.role!r} is not permitted")


def _resolve_idempotency_resident_id(
    conn: sqlite3.Connection, identity: CallerIdentity
) -> str | None:
    """Return identity.resident_id only if backed by an actual residents FK row."""
    row = conn.execute("SELECT id FROM residents WHERE id = ?;", (identity.resident_id,)).fetchone()
    return str(row["id"]) if row is not None else None


# -----------------------------------------------------------------------------
# Request DTOs
# -----------------------------------------------------------------------------
class ChoreCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    description: str | None = None
    effort_points: int = Field(default=2, ge=1, le=5)
    assignment_mode: Literal["round_robin", "effort_normalized_least_done", "claimable_pool"]
    recurrence_rrule: str | None = None
    schedule_type: Literal["fixed_rrule", "after_completion", "ha_state_trigger"] = "fixed_rrule"
    after_completion_days: int | None = Field(default=None, ge=1)
    ha_trigger_entity_id: str | None = None
    ha_trigger_state: str | None = None
    grace_hours: int = Field(default=24, ge=0)
    excluded_resident_ids: list[str] = Field(default_factory=list)
    rotation_order: list[str] = Field(default_factory=list)
    nfc_tag_id: str | None = None
    is_active: bool = True


class ChoreUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = None
    effort_points: int | None = Field(default=None, ge=1, le=5)
    assignment_mode: (
        Literal["round_robin", "effort_normalized_least_done", "claimable_pool"] | None
    ) = None
    recurrence_rrule: str | None = None
    schedule_type: Literal["fixed_rrule", "after_completion", "ha_state_trigger"] | None = None
    after_completion_days: int | None = Field(default=None, ge=1)
    ha_trigger_entity_id: str | None = None
    ha_trigger_state: str | None = None
    grace_hours: int | None = Field(default=None, ge=0)
    excluded_resident_ids: list[str] | None = None
    rotation_order: list[str] | None = None
    nfc_tag_id: str | None = None
    is_active: bool | None = None


class CompleteChoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    completed_by_resident_id: str | None = None
    channel: Literal[
        "ingress_ui", "external_portal", "kiosk", "actionable_notification", "nfc_tag", "assist"
    ]


class SkipChoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["snooze_4h", "snooze_1d", "away_skip"]
    reason: str | None = Field(default=None, max_length=300)


class SwapChoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["request", "accept", "decline"]
    target_resident_id: str | None = None
    note: str | None = Field(default=None, max_length=300)


class ThankChoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    emoji: str = Field(default="🙏", max_length=16)
    note: str | None = Field(default=None, max_length=200)


class ConsumableCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    category: str | None = Field(default=None, max_length=80)
    quantity: float | None = Field(default=None, ge=0)
    unit: str | None = Field(default=None, max_length=32)
    brand_note: str | None = Field(default=None, max_length=160)
    urgency: Literal["low", "normal", "urgent"] = "normal"
    preferred_store: str | None = Field(default=None, max_length=120)
    nfc_tag_id: str | None = Field(default=None, max_length=128)
    stock_qty: float | None = Field(default=None, ge=0)
    min_stock_qty: float | None = Field(default=None, ge=0)
    par_level_qty: float | None = Field(default=None, ge=0)
    barcode_ean: str | None = Field(default=None, max_length=32)
    best_before_date: IsoDateStr | None = None
    cost_mode: Literal["bought_it_auto_split", "who_bought_last"] = "bought_it_auto_split"
    funding_source: Literal["equal_split", "house_kitty"] = "equal_split"
    sync_ha_todo: bool = True


class ConsumableUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=160)
    category: str | None = Field(default=None, max_length=80)
    quantity: float | None = Field(default=None, ge=0)
    unit: str | None = Field(default=None, max_length=32)
    brand_note: str | None = Field(default=None, max_length=160)
    urgency: Literal["low", "normal", "urgent"] | None = None
    preferred_store: str | None = Field(default=None, max_length=120)
    nfc_tag_id: str | None = Field(default=None, max_length=128)
    stock_qty: float | None = Field(default=None, ge=0)
    min_stock_qty: float | None = Field(default=None, ge=0)
    par_level_qty: float | None = Field(default=None, ge=0)
    barcode_ean: str | None = Field(default=None, max_length=32)
    best_before_date: IsoDateStr | None = None
    cost_mode: Literal["bought_it_auto_split", "who_bought_last"] | None = None
    funding_source: Literal["equal_split", "house_kitty"] | None = None
    status: Literal["NEEDED", "IN_STOCK", "ARCHIVED"] | None = None


class BoughtConsumableRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bought_by_resident_id: str | None = None
    amount_cents: NonNegativeStrictInt64 | None = None
    purchased_qty: float | None = Field(default=None, ge=0.01)
    funding_source: Literal["equal_split", "house_kitty", "turn_rotation_no_ledger"]
    receipt_attachment_id: str | None = None


class ShoppingTripPingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store_name: str = Field(min_length=1, max_length=120)
    eta_minutes: int = Field(default=20, ge=5, le=240)


class ConsumeStockRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    delta_qty: float = Field(default=1.0, ge=0.01)


class ScanBarcodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    barcode_ean: str = Field(min_length=4, max_length=32)
    action: Literal["lookup", "mark_needed", "restock"]
    default_name: str | None = Field(default=None, max_length=160)


class MaintenanceCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1)
    category: Literal[
        "plumbing", "electrical", "appliance", "structural", "pest", "internet", "other"
    ]
    location: str = Field(min_length=1)
    severity: Literal["urgent", "high", "normal", "low"] = "normal"


class MaintenanceUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: (
        Literal[
            "REPORTED", "TRIAGED", "LANDLORD_NOTIFIED", "TRADIE_SCHEDULED", "RESOLVED", "CLOSED"
        ]
        | None
    ) = None
    severity: Literal["urgent", "high", "normal", "low"] | None = None
    tradie_scheduled_at: UtcDateTimeStr | None = None


class PollCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    description: str | None = None
    ballot_type: Literal["named", "anonymous_ballot"]
    options: list[str] = Field(min_length=2)
    quorum_bps: int = Field(default=7500, ge=1, le=10000)
    tie_break_rule: Literal["status_quo_wins", "reopen_discussion"] = "status_quo_wins"
    closes_at: UtcDateTimeStr


class PollVoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    option_id: str


class CalendarEventCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    description: str | None = None
    event_type: Literal[
        "overnight_guest",
        "gathering",
        "quiet_hours",
        "routine_inspection",
        "bin_night",
        "bill_due",
        "chore",
        "maintenance",
        "other",
    ]
    starts_at: UtcDateTimeStr
    ends_at: UtcDateTimeStr
    all_day: bool = False
    visibility: Literal["PUBLIC_GUEST", "HOUSE"] = "HOUSE"
    recurrence_rrule: str | None = None
    participant_resident_ids: list[str] = Field(default_factory=list)
    color_token: str | None = None


class CalendarEventUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    event_type: (
        Literal[
            "overnight_guest",
            "gathering",
            "quiet_hours",
            "routine_inspection",
            "bin_night",
            "bill_due",
            "chore",
            "maintenance",
            "other",
        ]
        | None
    ) = None
    starts_at: UtcDateTimeStr | None = None
    ends_at: UtcDateTimeStr | None = None
    all_day: bool | None = None
    visibility: Literal["PUBLIC_GUEST", "HOUSE"] | None = None
    recurrence_rrule: str | None = None
    participant_resident_ids: list[str] | None = None
    color_token: str | None = None


class CalendarSubscriptionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_bills: bool = True
    include_chores: bool = True
    include_meals: bool = False


class MealPlanCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meal_date: IsoDateStr
    meal_slot: Literal["breakfast", "lunch", "dinner", "prep"] = "dinner"
    title: str = Field(min_length=1, max_length=200)
    cook_resident_id: str | None = None
    participant_resident_ids: list[str] = Field(default_factory=list)
    ingredients: list[str] = Field(default_factory=list)
    recipe_url: str | None = None
    notes: str | None = None


class MealPlanUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meal_date: IsoDateStr | None = None
    meal_slot: Literal["breakfast", "lunch", "dinner", "prep"] | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    cook_resident_id: str | None = None
    participant_resident_ids: list[str] | None = None
    ingredients: list[str] | None = None
    recipe_url: str | None = None
    linked_bill_id: str | None = None
    notes: str | None = None


class AssetCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    category: Literal[
        "appliance", "furniture", "kitchen", "electronics", "utility_shutoff", "tool", "other"
    ]
    ownership_scope: Literal[
        "SHARED_HOUSE", "PERSONAL_BORROWABLE", "PERSONAL_DO_NOT_USE", "LANDLORD_FIXTURE"
    ]
    owner_resident_id: str | None = None
    borrowing_policy: Literal["open_shared", "ask_first", "no_borrowing"] = "ask_first"
    location: str | None = None
    serial_number: str | None = None
    purchase_date: IsoDateStr | None = None
    purchase_cost_cents: NonNegativeStrictInt64 | None = None
    currency: CurrencyCode | None = None
    warranty_expires_at: IsoDateStr | None = None
    receipt_attachment_id: str | None = None
    manual_attachment_id: str | None = None
    service_interval_days: int | None = Field(default=None, ge=1)
    next_service_due_at: IsoDateStr | None = None
    shutoff_notes: str | None = None
    buyout_rule: Literal[
        "none", "depreciated_split", "original_owner_keeps", "auction_or_donate"
    ] = "none"


class AssetUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=200)
    ownership_scope: (
        Literal["SHARED_HOUSE", "PERSONAL_BORROWABLE", "PERSONAL_DO_NOT_USE", "LANDLORD_FIXTURE"]
        | None
    ) = None
    borrowing_policy: Literal["open_shared", "ask_first", "no_borrowing"] | None = None
    location: str | None = None
    warranty_expires_at: IsoDateStr | None = None
    service_interval_days: int | None = Field(default=None, ge=1)
    next_service_due_at: IsoDateStr | None = None
    shutoff_notes: str | None = None
    buyout_rule: (
        Literal["none", "depreciated_split", "original_owner_keeps", "auction_or_donate"] | None
    ) = None


class AssetServiceLogCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_date: IsoDateStr
    summary: str = Field(min_length=1, max_length=500)
    cost_cents: NonNegativeStrictInt64 | None = None
    linked_bill_id: str | None = None


class ConditionReportCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    report_type: Literal[
        "entry_condition", "routine_inspection", "exit_condition", "damage_evidence"
    ]
    room_id: str | None = None
    area_label: str = Field(min_length=1, max_length=160)
    condition_status: Literal["clean_undamaged", "fair_wear", "pre_existing_defect", "needs_repair"]
    notes: str | None = None
    photo_attachment_id: str | None = None
    observed_at: UtcDateTimeStr | None = None


class ChecklistItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    area_name: str = Field(min_length=1, max_length=160)
    task_description: str = Field(min_length=1, max_length=300)
    effort_points: int = Field(default=2, ge=1, le=5)


class InspectionChecklistCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    scheduled_at: UtcDateTimeStr | None = None
    calendar_event_id: str | None = None
    items: list[ChecklistItemInput] = Field(min_length=1)


class ChecklistToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_done: bool | None = None
    claim: bool | None = None
    photo_attachment_id: str | None = None


class HouseRulesUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body_markdown: str = Field(min_length=1)


class AnnouncementCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    body_markdown: str = Field(min_length=1)
    is_pinned: bool = False
    show_on_kiosk: bool = True
    expires_at: UtcDateTimeStr | None = None


# -----------------------------------------------------------------------------
# Chores Endpoints
# -----------------------------------------------------------------------------
@router.get("/api/v1/chores")
def list_chores_route(
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_non_kiosk_member(identity)
    return chores_svc.list_chores(conn)


@router.post("/api/v1/chores", status_code=201)
def create_chore_route(
    body: ChoreCreateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return chores_svc.create_chore(
            conn,
            name=body.name,
            description=body.description,
            effort_points=body.effort_points,
            assignment_mode=body.assignment_mode,
            recurrence_rrule=body.recurrence_rrule,
            schedule_type=body.schedule_type,
            after_completion_days=body.after_completion_days,
            ha_trigger_entity_id=body.ha_trigger_entity_id,
            ha_trigger_state=body.ha_trigger_state,
            grace_hours=body.grace_hours,
            excluded_resident_ids=body.excluded_resident_ids,
            rotation_order=body.rotation_order,
            nfc_tag_id=body.nfc_tag_id,
            is_active=body.is_active,
            actor_resident_id=identity.resident_id,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            audit=audit,
        )
    except chores_svc.ChoreError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.patch("/api/v1/chores/{chore_id}")
def update_chore_route(
    chore_id: str,
    body: ChoreUpdateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return chores_svc.update_chore(
            conn,
            chore_id,
            body.model_dump(exclude_unset=True),
            actor_resident_id=identity.resident_id,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            audit=audit,
        )
    except chores_svc.ChoreError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.delete("/api/v1/chores/{chore_id}", status_code=204)
def delete_chore_route(
    chore_id: str,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> Response:
    try:
        chores_svc.delete_chore(
            conn,
            chore_id,
            actor_resident_id=identity.resident_id,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            audit=audit,
        )
    except chores_svc.ChoreError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return Response(status_code=204)


@router.get("/api/v1/chores/occurrences")
def list_chore_occurrences_route(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    if identity.role == "former_tenant":
        raise ApiError(403, "forbidden_role", "Former tenants cannot view chores")
    return chores_svc.list_chore_occurrences(
        conn, resident_id=identity.resident_id, role=identity.role
    )


@router.get("/api/v1/chores/fairness")
def get_chore_fairness_route(
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    return chores_svc.get_chore_fairness(conn)


@router.post("/api/v1/chores/occurrences/{occurrence_id}/complete")
async def complete_chore_occurrence_route(
    occurrence_id: str,
    body: CompleteChoreRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    if identity.role == "former_tenant":
        raise ApiError(403, "forbidden_role", "Former tenants cannot complete chores")

    endpoint = f"POST /api/v1/chores/occurrences/{occurrence_id}/complete"
    idem_resident_id = _resolve_idempotency_resident_id(conn, identity)
    if idem_resident_id is not None and (
        cached := check_idempotency_key(
            conn, resident_id=idem_resident_id, endpoint=endpoint, idempotency_key=idempotency_key
        )
    ):
        row = conn.execute(
            """
            SELECT ca.*, c.name AS chore_name
            FROM chore_assignments ca JOIN chores c ON c.id = ca.chore_id
            WHERE ca.id = ?;
            """,
            (cached[1] or occurrence_id,),
        ).fetchone()
        if row is not None:
            return chores_svc._row_to_occurrence(conn, row)

    if identity.role == "guest":
        occ = conn.execute(
            "SELECT assigned_resident_id FROM chore_assignments WHERE id = ?;", (occurrence_id,)
        ).fetchone()
        if occ is None:
            raise ApiError(404, "occurrence_not_found", "Chore occurrence not found")
        if occ["assigned_resident_id"] != identity.resident_id:
            raise ApiError(403, "forbidden", "Guests may only complete chores assigned to them")

    if body.completed_by_resident_id is not None:
        res_check = conn.execute(
            "SELECT id FROM residents WHERE id = ? AND is_active = 1;",
            (body.completed_by_resident_id,),
        ).fetchone()
        if res_check is None:
            raise ApiError(
                422,
                "invalid_resident_id",
                f"Resident {body.completed_by_resident_id!r} not found or inactive",
            )
        completer_id = str(res_check["id"])
    elif identity.listener == "core" or identity.token_scope == "kiosk":
        occ_row = conn.execute(
            "SELECT assigned_resident_id FROM chore_assignments WHERE id = ?;", (occurrence_id,)
        ).fetchone()
        if occ_row is None:
            raise ApiError(404, "occurrence_not_found", f"Occurrence {occurrence_id!r} not found")
        if not occ_row["assigned_resident_id"]:
            raise ApiError(
                422,
                "completed_by_resident_id_required",
                "completed_by_resident_id is required when completing an unassigned claimable_pool chore",
            )
        completer_id = str(occ_row["assigned_resident_id"])
    else:
        completer_id = identity.resident_id

    try:
        res = await chores_svc.complete_chore_occurrence(
            conn,
            occurrence_id=occurrence_id,
            completed_by_resident_id=completer_id,
            channel=body.channel,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            event_bus=registry.event_bus,
            audit=audit,
        )
    except chores_svc.ChoreError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc

    if idempotency_key and idem_resident_id is not None:
        with begin_immediate(conn):
            record_idempotency_key(
                conn,
                resident_id=idem_resident_id,
                endpoint=endpoint,
                idempotency_key=idempotency_key,
                response_status=200,
                resource_id=occurrence_id,
            )
    return res


@router.post("/api/v1/chores/occurrences/{occurrence_id}/skip")
def skip_chore_occurrence_route(
    occurrence_id: str,
    body: SkipChoreRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return chores_svc.skip_chore_occurrence(
            conn,
            occurrence_id=occurrence_id,
            mode=body.mode,
            reason=body.reason,
            actor_resident_id=identity.resident_id,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            audit=audit,
        )
    except chores_svc.ChoreError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.post("/api/v1/chores/occurrences/{occurrence_id}/swap")
def swap_chore_occurrence_route(
    occurrence_id: str,
    body: SwapChoreRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return chores_svc.swap_chore_occurrence(
            conn,
            occurrence_id=occurrence_id,
            action=body.action,
            actor_resident_id=identity.resident_id,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            target_resident_id=body.target_resident_id,
            note=body.note,
            audit=audit,
        )
    except chores_svc.ChoreError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.post("/api/v1/chores/occurrences/{occurrence_id}/thank", status_code=201)
def thank_chore_occurrence_route(
    occurrence_id: str,
    body: ThankChoreRequest | None = None,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    req = body or ThankChoreRequest()
    try:
        return chores_svc.thank_chore_occurrence(
            conn,
            occurrence_id=occurrence_id,
            from_resident_id=identity.resident_id,
            emoji=req.emoji,
            note=req.note,
        )
    except chores_svc.ChoreError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


# -----------------------------------------------------------------------------
# Consumables Endpoints
# -----------------------------------------------------------------------------
@router.get("/api/v1/consumables")
def list_consumables_route(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    if identity.role == "former_tenant":
        raise ApiError(403, "forbidden_role", "Former tenants cannot view supplies")
    return cons_svc.list_consumables(conn)


@router.post("/api/v1/consumables", status_code=201)
async def create_consumable_route(
    body: ConsumableCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    if identity.role in {"guest", "former_tenant"}:
        raise ApiError(403, "forbidden_role", "Guests and former tenants cannot add supplies")
    endpoint = "POST /api/v1/consumables"
    idem_resident_id = _resolve_idempotency_resident_id(conn, identity)
    if idem_resident_id is not None and (
        cached := check_idempotency_key(
            conn, resident_id=idem_resident_id, endpoint=endpoint, idempotency_key=idempotency_key
        )
    ):
        row = conn.execute("SELECT * FROM consumables WHERE id = ?;", (cached[1],)).fetchone()
        if row is not None:
            return cons_svc._row_to_consumable(row)

    try:
        created = await cons_svc.create_consumable(
            conn,
            name=body.name,
            category=body.category,
            quantity=body.quantity,
            unit=body.unit,
            brand_note=body.brand_note,
            urgency=body.urgency,
            preferred_store=body.preferred_store,
            nfc_tag_id=body.nfc_tag_id,
            stock_qty=body.stock_qty,
            min_stock_qty=body.min_stock_qty,
            par_level_qty=body.par_level_qty,
            barcode_ean=body.barcode_ean,
            best_before_date=body.best_before_date,
            cost_mode=body.cost_mode,
            funding_source=body.funding_source,
            sync_ha_todo=body.sync_ha_todo,
            added_by_resident_id=identity.resident_id,
            core_client=registry.extra.get("core_client"),
        )
    except cons_svc.ConsumableError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc

    if idempotency_key and idem_resident_id is not None:
        with begin_immediate(conn):
            record_idempotency_key(
                conn,
                resident_id=idem_resident_id,
                endpoint=endpoint,
                idempotency_key=idempotency_key,
                response_status=201,
                resource_id=str(created["id"]),
            )
    return created


@router.patch("/api/v1/consumables/{item_id}")
def update_consumable_route(
    item_id: str,
    body: ConsumableUpdateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return cons_svc.update_consumable(conn, item_id, body.model_dump(exclude_unset=True))
    except cons_svc.ConsumableError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.delete("/api/v1/consumables/{item_id}", status_code=204)
def delete_consumable_route(
    item_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    _require_non_kiosk_member(identity)
    try:
        cons_svc.delete_consumable(conn, item_id)
    except cons_svc.ConsumableError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return Response(status_code=204)


@router.post("/api/v1/consumables/{item_id}/bought")
async def mark_consumable_bought_route(
    item_id: str,
    body: BoughtConsumableRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> JSONResponse:
    if identity.role in {"guest", "former_tenant"}:
        raise ApiError(403, "forbidden_role", "Guests and former tenants cannot log purchases")

    is_kiosk = identity.token_scope == "kiosk"
    try:
        status_code, payload = await cons_svc.mark_consumable_bought(
            conn,
            item_id=item_id,
            funding_source=body.funding_source,
            bought_by_resident_id=body.bought_by_resident_id,
            amount_cents=body.amount_cents,
            purchased_qty=body.purchased_qty,
            receipt_attachment_id=body.receipt_attachment_id,
            caller_resident_id=identity.resident_id,
            caller_ha_user_id=identity.ha_user_id,
            caller_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            is_kiosk=is_kiosk,
            ledger=registry.ledger,
            action_queue=registry.action_queue,
            core_client=registry.extra.get("core_client"),
            audit=audit,
            idempotency_key=idempotency_key,
        )
    except cons_svc.ConsumableError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return JSONResponse(status_code=status_code, content=payload)


@router.post("/api/v1/consumables/shopping-trip-ping", status_code=202)
async def shopping_trip_ping_route(
    body: ShoppingTripPingRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, int]:
    _require_non_kiosk_member(identity)
    count = await cons_svc.send_shopping_trip_ping(
        conn,
        store_name=body.store_name,
        eta_minutes=body.eta_minutes,
        sender_resident_id=identity.resident_id,
        sender_display_name=identity.display_name,
        core_client=registry.extra.get("core_client"),
    )
    return {"notified_count": count}


@router.post("/api/v1/consumables/{item_id}/consume")
async def consume_consumable_stock_route(
    item_id: str,
    body: ConsumeStockRequest | None = None,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    if identity.role in {"guest", "former_tenant"}:
        raise ApiError(403, "forbidden_role", "Not permitted")
    req = body or ConsumeStockRequest()
    try:
        return await cons_svc.consume_consumable_stock(
            conn,
            item_id=item_id,
            delta_qty=req.delta_qty,
            core_client=registry.extra.get("core_client"),
        )
    except cons_svc.ConsumableError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.post("/api/v1/consumables/scan-barcode")
async def scan_consumable_barcode_route(
    body: ScanBarcodeRequest,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    if identity.role in {"guest", "former_tenant"}:
        raise ApiError(403, "forbidden_role", "Not permitted")
    try:
        return await cons_svc.scan_consumable_barcode(
            conn,
            barcode_ean=body.barcode_ean,
            action=body.action,
            default_name=body.default_name,
            caller_resident_id=identity.resident_id if identity.token_scope != "kiosk" else None,
            core_client=registry.extra.get("core_client"),
        )
    except cons_svc.ConsumableError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


# -----------------------------------------------------------------------------
# Maintenance Endpoints
# -----------------------------------------------------------------------------
@router.get("/api/v1/maintenance")
def list_maintenance_route(
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_non_kiosk_member(identity)
    return maint_svc.list_tickets(conn)


@router.post("/api/v1/maintenance", status_code=201)
def create_maintenance_route(
    body: MaintenanceCreateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    return maint_svc.create_ticket(
        conn,
        title=body.title,
        description=body.description,
        category=body.category,
        location=body.location,
        severity=body.severity,
        reported_by_resident_id=identity.resident_id,
        actor_ha_user_id=identity.ha_user_id,
        actor_display_name=identity.display_name,
        auth_channel=identity.auth_channel,
        audit=audit,
    )


@router.patch("/api/v1/maintenance/{ticket_id}")
def update_maintenance_route(
    ticket_id: str,
    body: MaintenanceUpdateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return maint_svc.update_ticket(
            conn,
            ticket_id=ticket_id,
            patch=body.model_dump(exclude_unset=True),
            actor_resident_id=identity.resident_id,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            audit=audit,
        )
    except maint_svc.MaintenanceError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.post("/api/v1/maintenance/{ticket_id}/entries", status_code=201)
async def add_maintenance_entry_route(
    ticket_id: str,
    note: str = Form(..., min_length=1, max_length=2000),
    photo: UploadFile | None = File(default=None),
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    photo_bytes: bytes | None = None
    photo_name: str | None = None
    if photo is not None:
        photo_bytes = await read_upload_bytes_capped(photo, options.max_upload_mb)
        photo_name = photo.filename
    try:
        return maint_svc.add_ticket_entry(
            conn,
            ticket_id=ticket_id,
            note=note,
            photo_bytes=photo_bytes,
            photo_filename=photo_name,
            options=options,
            actor_resident_id=identity.resident_id,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            audit=audit,
        )
    except maint_svc.MaintenanceError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.get("/api/v1/maintenance/{ticket_id}/landlord-packet")
async def get_landlord_packet_route(
    ticket_id: str,
    _identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> Response:
    try:
        pdf_bytes = await maint_svc.generate_landlord_packet_pdf(
            conn,
            ticket_id=ticket_id,
            options=options,
            pdf_renderer=registry.pdf_renderer,
            semaphore=registry.ocr_pdf_semaphore,
        )
    except maint_svc.MaintenanceError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="landlord-packet-{ticket_id}.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


# -----------------------------------------------------------------------------
# Polls Endpoints
# -----------------------------------------------------------------------------
@router.get("/api/v1/polls")
def list_polls_route(
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_non_kiosk_member(identity)
    return gov_svc.list_polls(conn, caller_resident_id=identity.resident_id)


@router.post("/api/v1/polls", status_code=201)
def create_poll_route(
    body: PollCreateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return gov_svc.create_poll(
            conn,
            title=body.title,
            description=body.description,
            ballot_type=body.ballot_type,
            options=body.options,
            quorum_bps=body.quorum_bps,
            tie_break_rule=body.tie_break_rule,
            closes_at=body.closes_at,
            created_by_resident_id=identity.resident_id,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            audit=audit,
        )
    except gov_svc.GovernanceError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.post("/api/v1/polls/{poll_id}/vote")
def cast_poll_vote_route(
    poll_id: str,
    body: PollVoteRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return gov_svc.cast_poll_vote(
            conn,
            poll_id=poll_id,
            option_id=body.option_id,
            resident_id=identity.resident_id,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            audit=audit,
        )
    except gov_svc.GovernanceError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.post("/api/v1/polls/{poll_id}/close")
def close_poll_route(
    poll_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return gov_svc.close_poll(
            conn,
            poll_id=poll_id,
            caller_resident_id=identity.resident_id,
            caller_role=identity.role,
            actor_ha_user_id=identity.ha_user_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            audit=audit,
        )
    except gov_svc.GovernanceError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


# -----------------------------------------------------------------------------
# Calendar & .ics Feed Endpoints
# -----------------------------------------------------------------------------
@router.get("/api/v1/calendar/events")
def list_calendar_events_route(
    start: str | None = Query(default=None),
    end: str | None = Query(default=None),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    if identity.role == "former_tenant":
        raise ApiError(403, "forbidden_role", "Former tenants cannot view house calendar")
    return cal_svc.list_calendar_events(conn, start=start, end=end, role=identity.role)


@router.post("/api/v1/calendar/events", status_code=201)
async def create_calendar_event_route(
    body: CalendarEventCreateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return await cal_svc.create_calendar_event(
            conn,
            title=body.title,
            description=body.description,
            event_type=body.event_type,
            starts_at=body.starts_at,
            ends_at=body.ends_at,
            all_day=body.all_day,
            visibility=body.visibility,
            recurrence_rrule=body.recurrence_rrule,
            participant_resident_ids=body.participant_resident_ids,
            color_token=body.color_token,
            created_by_resident_id=identity.resident_id,
            core_client=registry.extra.get("core_client"),
        )
    except cal_svc.CalendarError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.patch("/api/v1/calendar/events/{event_id}")
async def update_calendar_event_route(
    event_id: str,
    body: CalendarEventUpdateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return await cal_svc.update_calendar_event(
            conn,
            event_id=event_id,
            patch=body.model_dump(exclude_unset=True),
            core_client=registry.extra.get("core_client"),
        )
    except cal_svc.CalendarError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.delete("/api/v1/calendar/events/{event_id}", status_code=204)
async def delete_calendar_event_route(
    event_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> Response:
    _require_non_kiosk_member(identity)
    try:
        await cal_svc.delete_calendar_event(
            conn,
            event_id=event_id,
            core_client=registry.extra.get("core_client"),
        )
    except cal_svc.CalendarError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return Response(status_code=204)


@router.get("/api/v1/calendar/feed.ics")
def get_calendar_ics_feed_route(
    token: str = Query(..., min_length=32),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    try:
        ics_body = cal_svc.render_ics_feed(conn, token)
    except cal_svc.CalendarError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return Response(
        content=ics_body,
        media_type="text/calendar",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/api/v1/calendar/subscriptions")
def list_calendar_subscriptions_route(
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_non_kiosk_member(identity)
    return cal_svc.list_calendar_subscriptions(conn, resident_id=identity.resident_id)


@router.post("/api/v1/calendar/subscriptions", status_code=201)
def create_calendar_subscription_route(
    body: CalendarSubscriptionCreateRequest | None = None,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    req = body or CalendarSubscriptionCreateRequest()
    return cal_svc.create_calendar_subscription(
        conn,
        resident_id=identity.resident_id,
        include_bills=req.include_bills,
        include_chores=req.include_chores,
        include_meals=req.include_meals,
    )


@router.delete("/api/v1/calendar/subscriptions/{subscription_id}", status_code=204)
def revoke_calendar_subscription_route(
    subscription_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    _require_non_kiosk_member(identity)
    try:
        cal_svc.revoke_calendar_subscription(
            conn,
            subscription_id=subscription_id,
            caller_resident_id=identity.resident_id,
            caller_role=identity.role,
        )
    except cal_svc.CalendarError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return Response(status_code=204)


# -----------------------------------------------------------------------------
# Meal Plans Endpoints
# -----------------------------------------------------------------------------
@router.get("/api/v1/meals")
def list_meals_route(
    from_date: IsoDateStr | None = Query(default=None),
    to_date: IsoDateStr | None = Query(default=None),
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_non_kiosk_member(identity)
    return cal_svc.list_meal_plans(conn, from_date=from_date, to_date=to_date)


@router.post("/api/v1/meals", status_code=201)
def create_meal_route(
    body: MealPlanCreateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    return cal_svc.create_meal_plan(
        conn,
        meal_date=body.meal_date,
        meal_slot=body.meal_slot,
        title=body.title,
        cook_resident_id=body.cook_resident_id,
        participant_resident_ids=body.participant_resident_ids,
        ingredients=body.ingredients,
        recipe_url=body.recipe_url,
        notes=body.notes,
    )


@router.patch("/api/v1/meals/{meal_id}")
def update_meal_route(
    meal_id: str,
    body: MealPlanUpdateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return cal_svc.update_meal_plan(
            conn, meal_id=meal_id, patch=body.model_dump(exclude_unset=True)
        )
    except cal_svc.CalendarError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.delete("/api/v1/meals/{meal_id}", status_code=204)
def delete_meal_route(
    meal_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    _require_non_kiosk_member(identity)
    try:
        cal_svc.delete_meal_plan(conn, meal_id)
    except cal_svc.CalendarError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return Response(status_code=204)


@router.post("/api/v1/meals/{meal_id}/push-ingredients")
async def push_meal_ingredients_route(
    meal_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return await cal_svc.push_meal_ingredients_to_supplies(
            conn,
            meal_id=meal_id,
            caller_resident_id=identity.resident_id,
            core_client=registry.extra.get("core_client"),
        )
    except cal_svc.CalendarError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


# -----------------------------------------------------------------------------
# Household Assets & Service Logs Endpoints
# -----------------------------------------------------------------------------
@router.get("/api/v1/assets")
def list_assets_route(
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_non_kiosk_member(identity)
    return assets_svc.list_assets(conn)


@router.post("/api/v1/assets", status_code=201)
def create_asset_route(
    body: AssetCreateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return assets_svc.create_asset(conn, body.model_dump())
    except assets_svc.AssetError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.get("/api/v1/assets/{asset_id}")
def get_asset_route(
    asset_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return assets_svc.get_asset(conn, asset_id)
    except assets_svc.AssetError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.patch("/api/v1/assets/{asset_id}")
def update_asset_route(
    asset_id: str,
    body: AssetUpdateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return assets_svc.update_asset(conn, asset_id, body.model_dump(exclude_unset=True))
    except assets_svc.AssetError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.delete("/api/v1/assets/{asset_id}", status_code=204)
def delete_asset_route(
    asset_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    _require_non_kiosk_member(identity)
    try:
        assets_svc.delete_asset(conn, asset_id)
    except assets_svc.AssetError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return Response(status_code=204)


@router.get("/api/v1/assets/{asset_id}/service-logs")
def list_asset_service_logs_route(
    asset_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_non_kiosk_member(identity)
    try:
        return assets_svc.list_service_logs(conn, asset_id)
    except assets_svc.AssetError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.post("/api/v1/assets/{asset_id}/service-logs", status_code=201)
def add_asset_service_log_route(
    asset_id: str,
    body: AssetServiceLogCreateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    try:
        return assets_svc.add_service_log(
            conn,
            asset_id=asset_id,
            service_date=body.service_date,
            summary=body.summary,
            cost_cents=body.cost_cents,
            linked_bill_id=body.linked_bill_id,
            performed_by_resident_id=identity.resident_id,
        )
    except assets_svc.AssetError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


# -----------------------------------------------------------------------------
# Condition Reports, Inspection Checklists, House Rules & Announcements
# -----------------------------------------------------------------------------
@router.get("/api/v1/condition-reports")
def list_condition_reports_route(
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_non_kiosk_member(identity)
    return gov_svc.list_condition_reports(conn)


@router.post("/api/v1/condition-reports", status_code=201)
def create_condition_report_route(
    body: ConditionReportCreateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    return gov_svc.create_condition_report(
        conn,
        report_type=body.report_type,
        room_id=body.room_id,
        area_label=body.area_label,
        condition_status=body.condition_status,
        notes=body.notes,
        photo_attachment_id=body.photo_attachment_id,
        observed_at=body.observed_at,
        reported_by_resident_id=identity.resident_id,
    )


@router.get("/api/v1/inspection-checklists")
def list_inspection_checklists_route(
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_non_kiosk_member(identity)
    return gov_svc.list_inspection_checklists(conn)


@router.post("/api/v1/inspection-checklists", status_code=201)
def create_inspection_checklist_route(
    body: InspectionChecklistCreateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    return gov_svc.create_inspection_checklist(
        conn,
        title=body.title,
        scheduled_at=body.scheduled_at,
        calendar_event_id=body.calendar_event_id,
        items=[it.model_dump() for it in body.items],
        created_by_resident_id=identity.resident_id,
    )


@router.post("/api/v1/inspection-checklists/{checklist_id}/items/{item_id}/toggle")
def toggle_inspection_checklist_item_route(
    checklist_id: str,
    item_id: str,
    body: ChecklistToggleRequest | None = None,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    req = body or ChecklistToggleRequest()
    try:
        return gov_svc.toggle_inspection_checklist_item(
            conn,
            checklist_id=checklist_id,
            item_id=item_id,
            resident_id=identity.resident_id,
            is_done=req.is_done,
            claim=req.claim,
            photo_attachment_id=req.photo_attachment_id,
        )
    except gov_svc.GovernanceError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.get("/api/v1/house-rules")
def get_house_rules_route(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    if identity.role == "former_tenant":
        raise ApiError(403, "forbidden_role", "Former tenants cannot view house rules")
    return gov_svc.get_current_house_rules(conn)


@router.put("/api/v1/house-rules")
def update_house_rules_route(
    body: HouseRulesUpdateRequest,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    return gov_svc.publish_house_rules(
        conn,
        title=body.title,
        body_markdown=body.body_markdown,
        actor_resident_id=identity.resident_id,
        actor_ha_user_id=identity.ha_user_id,
        actor_display_name=identity.display_name,
        auth_channel=identity.auth_channel,
        audit=audit,
    )


@router.post("/api/v1/house-rules/acknowledge")
def acknowledge_house_rules_route(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    if identity.role == "former_tenant":
        raise ApiError(403, "forbidden_role", "Former tenants cannot acknowledge rules")
    try:
        return gov_svc.acknowledge_house_rules(conn, resident_id=identity.resident_id)
    except gov_svc.GovernanceError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc


@router.get("/api/v1/house-rules/history")
def list_house_rules_history_route(
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    _require_non_kiosk_member(identity)
    return gov_svc.list_house_rules_history(conn)


@router.get("/api/v1/announcements")
def list_announcements_route(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[dict[str, Any]]:
    if identity.role == "former_tenant":
        raise ApiError(403, "forbidden_role", "Former tenants cannot view announcements")
    return gov_svc.list_announcements(conn, kiosk_only=(identity.token_scope == "kiosk"))


@router.post("/api/v1/announcements", status_code=201)
def create_announcement_route(
    body: AnnouncementCreateRequest,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    _require_non_kiosk_member(identity)
    return gov_svc.create_announcement(
        conn,
        title=body.title,
        body_markdown=body.body_markdown,
        is_pinned=body.is_pinned,
        show_on_kiosk=body.show_on_kiosk,
        expires_at=body.expires_at,
        author_resident_id=identity.resident_id,
        actor_ha_user_id=identity.ha_user_id,
        actor_display_name=identity.display_name,
        auth_channel=identity.auth_channel,
        audit=audit,
    )


@router.delete("/api/v1/announcements/{announcement_id}", status_code=204)
def delete_announcement_route(
    announcement_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    _require_non_kiosk_member(identity)
    try:
        gov_svc.delete_announcement(
            conn,
            announcement_id=announcement_id,
            caller_resident_id=identity.resident_id,
            caller_role=identity.role,
        )
    except gov_svc.GovernanceError as exc:
        raise ApiError(exc.status_code, exc.error_code, exc.message) from exc
    return Response(status_code=204)
