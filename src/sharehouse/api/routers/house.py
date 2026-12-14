"""House settings, rooms, and anti-surveillance self-only privacy router."""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    get_service_registry,
    require_admin,
    require_any_resident,
    require_member_or_admin,
)
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.ha.submeter import MeterKind, infer_meter_kind, is_power_meter_state
from sharehouse.schemas.common import (
    NonNegativeStrictInt64,
    RetentionWindow,
    SettlementMode,
    SplitStrategy,
    VacancyPolicy,
)
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import CallerIdentity
from sharehouse.security.vault import VaultLockedError

router = APIRouter(tags=["House"])


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class HouseSettingsDTO(BaseModel):
    house_id: str
    house_name: str
    property_address: str | None = None
    property_postcode: str | None = None
    default_currency: str
    timezone: str
    vacancy_policy: VacancyPolicy
    total_vacancy_fallback: str
    late_fee_policy: str
    kitty_low_threshold_cents: NonNegativeStrictInt64
    kitty_move_out_policy: str
    max_overpayment_cents: NonNegativeStrictInt64
    raw_artifact_retention: RetentionWindow
    former_tenant_grace_days: int
    away_mode_prompt_days: int
    default_split_strategy: SplitStrategy
    settlement_mode: SettlementMode
    peer_approve_bills_enabled: bool
    cloud_llm_enabled: bool
    house_payid_type: str | None = None
    house_payid_value: str | None = None
    house_bsb: str | None = None
    house_account_number: str | None = None
    ha_todo_entity_id: str | None = None
    ha_calendar_entity_id: str | None = None
    bin_schedule: list[dict[str, Any]] = Field(default_factory=list)
    wifi_ssid: str | None = None
    wifi_security: str | None = None
    landlord_name: str | None = None
    landlord_email: str | None = None
    landlord_phone: str | None = None
    property_manager_agency: str | None = None


class HouseSettingsUpdateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    house_name: str | None = Field(default=None, min_length=1, max_length=200)
    property_address: str | None = None
    property_postcode: str | None = None
    vacancy_policy: VacancyPolicy | None = None
    total_vacancy_fallback: str | None = Field(
        default=None, pattern="^(charge_house_fund|charge_landlord)$"
    )
    late_fee_policy: str | None = Field(
        default=None,
        pattern="^(shared_equal|proportional_to_delinquent_arrears|custom_hitl_override)$",
    )
    kitty_low_threshold_cents: NonNegativeStrictInt64 | None = None
    kitty_move_out_policy: str | None = Field(
        default=None, pattern="^(non_refundable_pool|pro_rata_refund)$"
    )
    max_overpayment_cents: NonNegativeStrictInt64 | None = None
    raw_artifact_retention: RetentionWindow | None = None
    former_tenant_grace_days: int | None = Field(default=None, ge=0)
    away_mode_prompt_days: int | None = Field(default=None, ge=1)
    default_split_strategy: SplitStrategy | None = None
    settlement_mode: SettlementMode | None = None
    peer_approve_bills_enabled: bool | None = None
    cloud_llm_enabled: bool | None = None
    house_payid_type: str | None = Field(default=None, pattern="^(email|phone|abn|org_id)$")
    house_payid_value: str | None = None
    house_bsb: str | None = None
    house_account_number: str | None = None
    ha_todo_entity_id: str | None = None
    ha_calendar_entity_id: str | None = None
    bin_schedule: list[dict[str, Any]] | None = None
    wifi_ssid: str | None = None
    wifi_security: str | None = Field(default=None, pattern="^(WPA|WPA2|WPA3|nopass)$")
    landlord_name: str | None = None
    landlord_email: str | None = None
    landlord_phone: str | None = None
    property_manager_agency: str | None = None


class RoomDTO(BaseModel):
    id: str
    name: str
    weight_milli: int = Field(ge=1)
    base_rent_cents: NonNegativeStrictInt64 | None = None
    ha_submeter_entity_id: str | None = None
    is_active: bool


class RoomCreateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    weight_milli: int = Field(default=1000, ge=1)
    base_rent_cents: NonNegativeStrictInt64 | None = None
    ha_submeter_entity_id: str | None = None


class RoomUpdateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=120)
    weight_milli: int | None = Field(default=None, ge=1)
    base_rent_cents: NonNegativeStrictInt64 | None = None
    ha_submeter_entity_id: str | None = None
    is_active: bool | None = None


class ResidentPrivacySettingsDTO(BaseModel):
    resident_id: str
    presence_away_opt_in: bool
    ha_person_entity_id: str | None = None
    presence_status: str
    away_since_date: str | None = None
    submeter_attribution_opt_in: bool
    ha_submeter_entity_ids: list[str] = Field(default_factory=list)


class ResidentPrivacySettingsUpdateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    presence_away_opt_in: bool | None = None
    ha_person_entity_id: str | None = None
    submeter_attribution_opt_in: bool | None = None
    ha_submeter_entity_ids: list[str] | None = None


_HA_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


class HaPowerMeterAttributionSummaryDTO(BaseModel):
    meter_id: str
    resident_id: str
    resident_name: str
    attribution_pct_bps: int


class HaPowerMeterCandidateDTO(BaseModel):
    entity_id: str
    friendly_name: str
    device_class: str | None = None
    state_class: str | None = None
    unit_of_measurement: str | None = None
    current_state: str | None = None
    suggested_meter_kind: MeterKind
    already_attributed_to: list[HaPowerMeterAttributionSummaryDTO] = Field(default_factory=list)


class HaPowerMetersDiscoveryResponseDTO(BaseModel):
    available: bool
    reason: str | None = None
    entities: list[HaPowerMeterCandidateDTO] = Field(default_factory=list)


class ResidentPowerMeterDTO(BaseModel):
    id: str
    resident_id: str
    resident_name: str
    ha_entity_id: str
    device_label: str
    meter_kind: MeterKind
    unit_of_measurement: str | None = None
    attribution_pct_bps: int
    is_active: bool
    created_by_resident_id: str | None = None
    created_at: str
    updated_at: str


class ResidentPowerMeterListResponseDTO(BaseModel):
    items: list[ResidentPowerMeterDTO]


class ResidentPowerMeterCreateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resident_id: str | None = None
    ha_entity_id: str = Field(min_length=3, max_length=200)
    device_label: str = Field(min_length=1, max_length=160)
    meter_kind: MeterKind = "energy_kwh"
    unit_of_measurement: str | None = Field(default=None, max_length=32)
    attribution_pct_bps: StrictInt = Field(default=10000, ge=1, le=10000)


class ResidentPowerMeterUpdateDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resident_id: str | None = None
    device_label: str | None = Field(default=None, min_length=1, max_length=160)
    meter_kind: MeterKind | None = None
    unit_of_measurement: str | None = Field(default=None, max_length=32)
    attribution_pct_bps: StrictInt | None = Field(default=None, ge=1, le=10000)
    is_active: bool | None = None


class ResidentPowerMeterDeleteResponseDTO(BaseModel):
    deleted: bool
    id: str


def _row_to_house_dto(row: sqlite3.Row, *, role: str) -> HouseSettingsDTO:
    is_guest = role == "guest"
    bin_raw = row["bin_schedule_json"] or "[]"
    bins = json.loads(str(bin_raw))
    return HouseSettingsDTO(
        house_id=str(row["house_id"]),
        house_name=str(row["house_name"]),
        property_address=None if is_guest else row["property_address"],
        property_postcode=None if is_guest else row["property_postcode"],
        default_currency=str(row["default_currency"]),
        timezone=str(row["timezone"]),
        vacancy_policy=row["vacancy_policy"],
        total_vacancy_fallback=str(row["total_vacancy_fallback"]),
        late_fee_policy=str(row["late_fee_policy"]),
        kitty_low_threshold_cents=int(row["kitty_low_threshold_cents"]),
        kitty_move_out_policy=str(row["kitty_move_out_policy"]),
        max_overpayment_cents=int(row["max_overpayment_cents"]),
        raw_artifact_retention=row["raw_artifact_retention"],
        former_tenant_grace_days=int(row["former_tenant_grace_days"]),
        away_mode_prompt_days=int(row["away_mode_prompt_days"]),
        default_split_strategy=row["default_split_strategy"],
        settlement_mode=row["settlement_mode"],
        peer_approve_bills_enabled=bool(int(row["peer_approve_bills_enabled"])),
        cloud_llm_enabled=bool(int(row["cloud_llm_enabled"])),
        house_payid_type=None if is_guest else row["house_payid_type"],
        house_payid_value=None if is_guest else row["house_payid_value"],
        house_bsb=None if is_guest else row["house_bsb"],
        house_account_number=None if is_guest else row["house_account_number"],
        ha_todo_entity_id=row["ha_todo_entity_id"],
        ha_calendar_entity_id=row["ha_calendar_entity_id"],
        bin_schedule=bins if isinstance(bins, list) else [],
        wifi_ssid=row["wifi_ssid"],
        wifi_security=row["wifi_security"],
        landlord_name=None if is_guest else row["landlord_name"],
        landlord_email=None if is_guest else row["landlord_email"],
        landlord_phone=None if is_guest else row["landlord_phone"],
        property_manager_agency=None if is_guest else row["property_manager_agency"],
    )


def _row_to_room_dto(row: sqlite3.Row) -> RoomDTO:
    return RoomDTO(
        id=str(row["id"]),
        name=str(row["name"]),
        weight_milli=int(row["weight_milli"]),
        base_rent_cents=int(row["base_rent_cents"]) if row["base_rent_cents"] is not None else None,
        ha_submeter_entity_id=row["ha_submeter_entity_id"],
        is_active=bool(int(row["is_active"])),
    )


@router.get("/api/v1/house", response_model=HouseSettingsDTO)
def get_house_settings(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> HouseSettingsDTO:
    row = conn.execute("SELECT * FROM house_settings WHERE house_id = 'default';").fetchone()
    if row is None:
        raise ApiError(404, "house_not_initialized", "Household settings not initialized")
    return _row_to_house_dto(row, role=identity.role)


@router.patch("/api/v1/house", response_model=HouseSettingsDTO)
def update_house_settings(
    body: HouseSettingsUpdateDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> HouseSettingsDTO:
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        row = conn.execute("SELECT * FROM house_settings WHERE house_id = 'default';").fetchone()
        if row is None:
            raise ApiError(404, "house_not_initialized", "Household settings not initialized")
        return _row_to_house_dto(row, role=identity.role)

    col_map: dict[str, str] = {
        "bin_schedule": "bin_schedule_json",
    }
    now_iso = _utc_now_iso()

    with begin_immediate(conn):
        cur = conn.execute("SELECT * FROM house_settings WHERE house_id = 'default';").fetchone()
        if cur is None:
            raise ApiError(404, "house_not_initialized", "Household settings not initialized")

        # Validate payid co-dependency
        eff_payid_type = (
            updates["house_payid_type"]
            if "house_payid_type" in updates
            else cur["house_payid_type"]
        )
        eff_payid_val = (
            updates["house_payid_value"]
            if "house_payid_value" in updates
            else cur["house_payid_value"]
        )
        if (eff_payid_type is None) != (eff_payid_val is None):
            raise ApiError(
                400,
                "invalid_payid",
                "house_payid_type and house_payid_value must both be set or both null",
            )

        set_clauses: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_iso]
        for key, val in updates.items():
            col = col_map.get(key, key)
            if key == "bin_schedule":
                db_val: Any = json.dumps(val)
            elif isinstance(val, bool):
                db_val = 1 if val else 0
            else:
                db_val = val
            set_clauses.append(f"{col} = ?")
            params.append(db_val)

        params.append("default")
        conn.execute(
            f"UPDATE house_settings SET {', '.join(set_clauses)} WHERE house_id = ?;",
            tuple(params),
        )
        updated = conn.execute(
            "SELECT * FROM house_settings WHERE house_id = 'default';"
        ).fetchone()
        assert updated is not None
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="house.settings_updated",
                entity_type="house_settings",
                entity_id="default",
                diff={"updated_fields": sorted(updates.keys())},
                in_existing_transaction=True,
            )
        return _row_to_house_dto(updated, role=identity.role)


@router.get("/api/v1/rooms", response_model=list[RoomDTO])
def list_rooms(
    _identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[RoomDTO]:
    rows = conn.execute(
        "SELECT * FROM rooms WHERE house_id = 'default' ORDER BY name ASC;"
    ).fetchall()
    return [_row_to_room_dto(r) for r in rows]


@router.post("/api/v1/rooms", response_model=RoomDTO, status_code=201)
def create_room(
    body: RoomCreateDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> RoomDTO:
    room_id = f"rm_{uuid.uuid4().hex[:14]}"
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        dup = conn.execute(
            "SELECT id FROM rooms WHERE house_id = 'default' AND name = ?;",
            (body.name,),
        ).fetchone()
        if dup is not None:
            raise ApiError(409, "room_name_conflict", f"Room {body.name!r} already exists")
        conn.execute(
            """
            INSERT INTO rooms (
                id, house_id, name, weight_milli, base_rent_cents,
                ha_submeter_entity_id, is_active, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, 1, ?, ?);
            """,
            (
                room_id,
                body.name,
                body.weight_milli,
                body.base_rent_cents,
                body.ha_submeter_entity_id,
                now_iso,
                now_iso,
            ),
        )
        row = conn.execute("SELECT * FROM rooms WHERE id = ?;", (room_id,)).fetchone()
        assert row is not None
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="room.created",
                entity_type="room",
                entity_id=room_id,
                diff={"name": body.name, "weight_milli": body.weight_milli},
                in_existing_transaction=True,
            )
        return _row_to_room_dto(row)


@router.patch("/api/v1/rooms/{room_id}", response_model=RoomDTO)
def update_room(
    room_id: str,
    body: RoomUpdateDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> RoomDTO:
    updates = body.model_dump(exclude_unset=True)
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        cur = conn.execute("SELECT * FROM rooms WHERE id = ?;", (room_id,)).fetchone()
        if cur is None:
            raise ApiError(404, "room_not_found", f"Room {room_id!r} not found")
        if "name" in updates and updates["name"] is not None:
            dup = conn.execute(
                "SELECT id FROM rooms WHERE house_id = ? AND name = ? AND id != ?;",
                (str(cur["house_id"]), updates["name"], room_id),
            ).fetchone()
            if dup is not None:
                raise ApiError(
                    409, "room_name_conflict", f"Room {updates['name']!r} already exists"
                )
        if updates:
            set_clauses = ["updated_at = ?"]
            params: list[Any] = [now_iso]
            for k, v in updates.items():
                set_clauses.append(f"{k} = ?")
                params.append((1 if v else 0) if isinstance(v, bool) else v)
            params.append(room_id)
            conn.execute(
                f"UPDATE rooms SET {', '.join(set_clauses)} WHERE id = ?;",
                tuple(params),
            )
        updated = conn.execute("SELECT * FROM rooms WHERE id = ?;", (room_id,)).fetchone()
        assert updated is not None
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="room.updated",
                entity_type="room",
                entity_id=room_id,
                diff=updates,
                in_existing_transaction=True,
            )
        return _row_to_room_dto(updated)


def _row_to_power_meter_dto(row: sqlite3.Row) -> ResidentPowerMeterDTO:
    kind: Literal["energy_kwh", "power_w"] = (
        "power_w" if str(row["meter_kind"]) == "power_w" else "energy_kwh"
    )
    return ResidentPowerMeterDTO(
        id=str(row["id"]),
        resident_id=str(row["resident_id"]),
        resident_name=str(row["resident_name"]),
        ha_entity_id=str(row["ha_entity_id"]),
        device_label=str(row["device_label"]),
        meter_kind=kind,
        unit_of_measurement=row["unit_of_measurement"],
        attribution_pct_bps=int(row["attribution_pct_bps"]),
        is_active=bool(int(row["is_active"])),
        created_by_resident_id=row["created_by_resident_id"],
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _load_power_meter_dto(conn: sqlite3.Connection, meter_id: str) -> ResidentPowerMeterDTO:
    row = conn.execute(
        """
        SELECT m.*, r.display_name AS resident_name
        FROM resident_power_meters m
        JOIN residents r ON r.id = m.resident_id
        WHERE m.id = ? AND m.house_id = 'default';
        """,
        (meter_id,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "power_meter_not_found", f"Power meter {meter_id!r} not found")
    return _row_to_power_meter_dto(row)


def _normalise_ha_entity_id(raw: str) -> str:
    normalised = raw.strip().lower()
    if not _HA_ENTITY_ID_RE.fullmatch(normalised):
        raise ApiError(
            422,
            "invalid_ha_entity_id",
            "ha_entity_id must match '<domain>.<object_id>' using lowercase letters, digits, and underscores",
        )
    return normalised


def _validate_target_resident_for_meter(conn: sqlite3.Connection, resident_id: str) -> None:
    row = conn.execute(
        "SELECT id, role, is_active FROM residents WHERE id = ? AND house_id = 'default';",
        (resident_id,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "resident_not_found", f"Resident {resident_id!r} not found")
    if int(row["is_active"]) != 1 or str(row["role"]) not in {"admin", "member"}:
        raise ApiError(
            422,
            "invalid_target_resident",
            "Power meters may only be attributed to active admin or member residents",
        )


@router.get("/api/v1/ha/power-meters", response_model=HaPowerMetersDiscoveryResponseDTO)
async def discover_ha_power_meters(
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> HaPowerMetersDiscoveryResponseDTO:
    """Read-only Home Assistant energy/power sensor discovery (GET /core/api/states)."""
    core_client = registry.extra.get("core_client")
    if core_client is None:
        return HaPowerMetersDiscoveryResponseDTO(
            available=False,
            reason="Home Assistant Core client is not configured",
            entities=[],
        )

    try:
        states = await core_client.list_states()
    except Exception as exc:
        return HaPowerMetersDiscoveryResponseDTO(
            available=False,
            reason=f"Unable to reach Home Assistant Core: {exc}",
            entities=[],
        )

    if states is None:
        return HaPowerMetersDiscoveryResponseDTO(
            available=False,
            reason="Home Assistant Core credentials are not configured",
            entities=[],
        )

    attr_rows = conn.execute(
        """
        SELECT m.id AS meter_id, m.resident_id, r.display_name AS resident_name,
               m.ha_entity_id, m.attribution_pct_bps
        FROM resident_power_meters m
        JOIN residents r ON r.id = m.resident_id
        WHERE m.house_id = 'default' AND m.is_active = 1
        ORDER BY r.display_name ASC, m.id ASC;
        """
    ).fetchall()
    attributions_by_entity: dict[str, list[HaPowerMeterAttributionSummaryDTO]] = {}
    for ar in attr_rows:
        ent_key = str(ar["ha_entity_id"]).strip().lower()
        attributions_by_entity.setdefault(ent_key, []).append(
            HaPowerMeterAttributionSummaryDTO(
                meter_id=str(ar["meter_id"]),
                resident_id=str(ar["resident_id"]),
                resident_name=str(ar["resident_name"]),
                attribution_pct_bps=int(ar["attribution_pct_bps"]),
            )
        )

    candidates: list[HaPowerMeterCandidateDTO] = []
    for st in states:
        if not is_power_meter_state(st):
            continue
        ent_id = str(st.get("entity_id") or "").strip().lower()
        attrs = st.get("attributes") if isinstance(st.get("attributes"), dict) else {}
        raw_friendly = attrs.get("friendly_name")
        friendly_name = str(raw_friendly).strip() if raw_friendly else ent_id
        device_class = str(attrs["device_class"]) if attrs.get("device_class") is not None else None
        state_class = str(attrs["state_class"]) if attrs.get("state_class") is not None else None
        unit = (
            str(attrs["unit_of_measurement"])
            if attrs.get("unit_of_measurement") is not None
            else None
        )
        current_state = str(st["state"]) if st.get("state") is not None else None
        candidates.append(
            HaPowerMeterCandidateDTO(
                entity_id=ent_id,
                friendly_name=friendly_name,
                device_class=device_class,
                state_class=state_class,
                unit_of_measurement=unit,
                current_state=current_state,
                suggested_meter_kind=infer_meter_kind(device_class, unit),
                already_attributed_to=attributions_by_entity.get(ent_id, []),
            )
        )

    candidates.sort(key=lambda c: (c.friendly_name.lower(), c.entity_id))
    return HaPowerMetersDiscoveryResponseDTO(available=True, reason=None, entities=candidates)


@router.get("/api/v1/power-meters", response_model=ResidentPowerMeterListResponseDTO)
def list_resident_power_meters(
    resident_id: str | None = Query(default=None),
    include_inactive: bool = Query(default=False),
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> ResidentPowerMeterListResponseDTO:
    clauses = ["m.house_id = 'default'"]
    params: list[Any] = []
    if resident_id is not None:
        clauses.append("m.resident_id = ?")
        params.append(resident_id)
    if not include_inactive:
        clauses.append("m.is_active = 1")
    where_sql = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT m.*, r.display_name AS resident_name
        FROM resident_power_meters m
        JOIN residents r ON r.id = m.resident_id
        WHERE {where_sql}
        ORDER BY r.display_name ASC, m.device_label ASC, m.ha_entity_id ASC;
        """,
        tuple(params),
    ).fetchall()
    return ResidentPowerMeterListResponseDTO(items=[_row_to_power_meter_dto(r) for r in rows])


@router.post("/api/v1/power-meters", response_model=ResidentPowerMeterDTO, status_code=201)
def create_resident_power_meter(
    body: ResidentPowerMeterCreateDTO,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> ResidentPowerMeterDTO:
    target_resident_id = body.resident_id or identity.resident_id
    if identity.role != "admin" and target_resident_id != identity.resident_id:
        raise ApiError(
            403,
            "forbidden_role",
            "Members may only attribute power-metered devices to themselves",
        )

    ha_entity_id = _normalise_ha_entity_id(body.ha_entity_id)
    device_label = body.device_label.strip()
    if not device_label:
        raise ApiError(422, "invalid_device_label", "device_label must not be blank")
    unit = body.unit_of_measurement.strip() if body.unit_of_measurement is not None else None
    if unit == "":
        unit = None

    meter_id = f"pm_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        _validate_target_resident_for_meter(conn, target_resident_id)

        dup = conn.execute(
            """
            SELECT id FROM resident_power_meters
            WHERE house_id = 'default' AND resident_id = ? AND ha_entity_id = ?;
            """,
            (target_resident_id, ha_entity_id),
        ).fetchone()
        if dup is not None:
            raise ApiError(
                409,
                "duplicate_power_meter",
                f"Power meter {ha_entity_id!r} is already attributed to this resident",
            )

        sum_row = conn.execute(
            """
            SELECT COALESCE(SUM(attribution_pct_bps), 0) AS total_bps
            FROM resident_power_meters
            WHERE house_id = 'default' AND ha_entity_id = ? AND is_active = 1;
            """,
            (ha_entity_id,),
        ).fetchone()
        existing_bps = int(sum_row["total_bps"]) if sum_row is not None else 0
        if existing_bps + body.attribution_pct_bps > 10000:
            raise ApiError(
                422,
                "attribution_exceeds_100_percent",
                (
                    f"Total active attribution for {ha_entity_id!r} would exceed 100% "
                    f"({existing_bps + body.attribution_pct_bps} bps > 10000 bps)"
                ),
            )

        conn.execute(
            """
            INSERT INTO resident_power_meters (
                id, house_id, resident_id, ha_entity_id, device_label,
                meter_kind, unit_of_measurement, attribution_pct_bps,
                is_active, created_by_resident_id, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, 1, ?, ?, ?);
            """,
            (
                meter_id,
                target_resident_id,
                ha_entity_id,
                device_label,
                body.meter_kind,
                unit,
                body.attribution_pct_bps,
                identity.resident_id,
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
                action="power_meter.created",
                entity_type="resident_power_meter",
                entity_id=meter_id,
                diff={
                    "resident_id": target_resident_id,
                    "ha_entity_id": ha_entity_id,
                    "device_label": device_label,
                    "meter_kind": body.meter_kind,
                    "unit_of_measurement": unit,
                    "attribution_pct_bps": body.attribution_pct_bps,
                },
                in_existing_transaction=True,
            )
        return _load_power_meter_dto(conn, meter_id)


@router.patch("/api/v1/power-meters/{meter_id}", response_model=ResidentPowerMeterDTO)
def update_resident_power_meter(
    meter_id: str,
    body: ResidentPowerMeterUpdateDTO,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> ResidentPowerMeterDTO:
    updates = body.model_dump(exclude_unset=True)
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        cur = conn.execute(
            "SELECT * FROM resident_power_meters WHERE id = ? AND house_id = 'default';",
            (meter_id,),
        ).fetchone()
        if cur is None:
            raise ApiError(404, "power_meter_not_found", f"Power meter {meter_id!r} not found")

        cur_resident_id = str(cur["resident_id"])
        if identity.role != "admin":
            if cur_resident_id != identity.resident_id:
                raise ApiError(
                    403,
                    "forbidden_role",
                    "Members may only modify their own power-metered devices",
                )
            if "resident_id" in updates and updates["resident_id"] != identity.resident_id:
                raise ApiError(
                    403,
                    "forbidden_role",
                    "Members cannot reassign a power-metered device to another resident",
                )

        if "resident_id" in updates:
            if updates["resident_id"] is None:
                raise ApiError(422, "invalid_target_resident", "resident_id cannot be null")
            new_resident_id = str(updates["resident_id"])
            if new_resident_id != cur_resident_id:
                _validate_target_resident_for_meter(conn, new_resident_id)
                dup = conn.execute(
                    """
                    SELECT id FROM resident_power_meters
                    WHERE house_id = 'default' AND resident_id = ? AND ha_entity_id = ? AND id != ?;
                    """,
                    (new_resident_id, str(cur["ha_entity_id"]), meter_id),
                ).fetchone()
                if dup is not None:
                    raise ApiError(
                        409,
                        "duplicate_power_meter",
                        f"Power meter {cur['ha_entity_id']!r} is already attributed to this resident",
                    )

        if "device_label" in updates:
            if updates["device_label"] is None or not str(updates["device_label"]).strip():
                raise ApiError(422, "invalid_device_label", "device_label must not be blank")
            updates["device_label"] = str(updates["device_label"]).strip()

        if "meter_kind" in updates and updates["meter_kind"] is None:
            raise ApiError(422, "invalid_meter_kind", "meter_kind cannot be null")
        if "attribution_pct_bps" in updates and updates["attribution_pct_bps"] is None:
            raise ApiError(422, "invalid_attribution_pct", "attribution_pct_bps cannot be null")
        if "is_active" in updates and updates["is_active"] is None:
            raise ApiError(422, "invalid_is_active", "is_active cannot be null")

        if "unit_of_measurement" in updates and updates["unit_of_measurement"] is not None:
            stripped_unit = str(updates["unit_of_measurement"]).strip()
            updates["unit_of_measurement"] = stripped_unit or None

        eff_bps = (
            int(updates["attribution_pct_bps"])
            if "attribution_pct_bps" in updates
            else int(cur["attribution_pct_bps"])
        )
        eff_active = (
            (1 if updates["is_active"] else 0) if "is_active" in updates else int(cur["is_active"])
        )
        if eff_active == 1:
            sum_row = conn.execute(
                """
                SELECT COALESCE(SUM(attribution_pct_bps), 0) AS other_bps
                FROM resident_power_meters
                WHERE house_id = 'default' AND ha_entity_id = ? AND is_active = 1 AND id != ?;
                """,
                (str(cur["ha_entity_id"]), meter_id),
            ).fetchone()
            other_bps = int(sum_row["other_bps"]) if sum_row is not None else 0
            if other_bps + eff_bps > 10000:
                raise ApiError(
                    422,
                    "attribution_exceeds_100_percent",
                    (
                        f"Total active attribution for {cur['ha_entity_id']!r} would exceed 100% "
                        f"({other_bps + eff_bps} bps > 10000 bps)"
                    ),
                )

        if updates:
            set_clauses = ["updated_at = ?"]
            params: list[Any] = [now_iso]
            for key, val in updates.items():
                set_clauses.append(f"{key} = ?")
                params.append((1 if val else 0) if isinstance(val, bool) else val)
            params.append(meter_id)
            conn.execute(
                f"UPDATE resident_power_meters SET {', '.join(set_clauses)} WHERE id = ?;",
                tuple(params),
            )
            with contextlib.suppress(VaultLockedError):
                audit.log_event(
                    conn,
                    actor_ha_user_id=identity.ha_user_id,
                    actor_resident_id=identity.resident_id,
                    actor_display_name=identity.display_name,
                    auth_channel=identity.auth_channel,
                    action="power_meter.updated",
                    entity_type="resident_power_meter",
                    entity_id=meter_id,
                    diff=updates,
                    in_existing_transaction=True,
                )

        return _load_power_meter_dto(conn, meter_id)


@router.delete(
    "/api/v1/power-meters/{meter_id}",
    response_model=ResidentPowerMeterDeleteResponseDTO,
)
def delete_resident_power_meter(
    meter_id: str,
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> ResidentPowerMeterDeleteResponseDTO:
    with begin_immediate(conn):
        cur = conn.execute(
            "SELECT * FROM resident_power_meters WHERE id = ? AND house_id = 'default';",
            (meter_id,),
        ).fetchone()
        if cur is None:
            raise ApiError(404, "power_meter_not_found", f"Power meter {meter_id!r} not found")
        if identity.role != "admin" and str(cur["resident_id"]) != identity.resident_id:
            raise ApiError(
                403,
                "forbidden_role",
                "Members may only delete their own power-metered devices",
            )
        conn.execute("DELETE FROM resident_power_meters WHERE id = ?;", (meter_id,))
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="power_meter.deleted",
                entity_type="resident_power_meter",
                entity_id=meter_id,
                diff={
                    "resident_id": str(cur["resident_id"]),
                    "ha_entity_id": str(cur["ha_entity_id"]),
                    "device_label": str(cur["device_label"]),
                },
                in_existing_transaction=True,
            )
    return ResidentPowerMeterDeleteResponseDTO(deleted=True, id=meter_id)


@router.get("/api/v1/privacy/sensors")
def get_sensor_transparency_ledger(
    _identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    bindings: list[dict[str, Any]] = []
    seen_resident_entities: set[tuple[str, str]] = set()

    pm_rows = conn.execute(
        """
        SELECT m.resident_id, r.display_name AS resident_name, m.ha_entity_id,
               m.device_label, m.meter_kind, m.attribution_pct_bps
        FROM resident_power_meters m
        JOIN residents r ON r.id = m.resident_id
        WHERE m.house_id = 'default' AND m.is_active = 1 AND r.is_active = 1
        ORDER BY r.display_name ASC, m.device_label ASC, m.ha_entity_id ASC;
        """
    ).fetchall()
    for pm in pm_rows:
        ent = str(pm["ha_entity_id"])
        rid = str(pm["resident_id"])
        seen_resident_entities.add((rid, ent.strip().lower()))
        bps = int(pm["attribution_pct_bps"])
        pct_str = f"{bps / 100:.2f}".rstrip("0").rstrip(".")
        kind_desc = "energy (kWh)" if str(pm["meter_kind"]) == "energy_kwh" else "power (W)"
        bindings.append(
            {
                "entity_id": ent,
                "domain": ent.split(".", 1)[0] if "." in ent else "sensor",
                "purpose": f"Per-person {kind_desc} attribution for {pm['device_label']} ({pct_str}%)",
                "retention_policy": "billing_period_kwh_delta_only",
                "opt_in_owner_resident_id": rid,
                "device_label": str(pm["device_label"]),
                "resident_name": str(pm["resident_name"]),
                "meter_kind": str(pm["meter_kind"]),
                "attribution_pct_bps": bps,
                "source": "resident_power_meter",
            }
        )

    room_rows = conn.execute(
        """
        SELECT id, name, ha_submeter_entity_id
        FROM rooms
        WHERE house_id = 'default' AND ha_submeter_entity_id IS NOT NULL AND is_active = 1;
        """
    ).fetchall()
    for rr in room_rows:
        ent = str(rr["ha_submeter_entity_id"])
        bindings.append(
            {
                "entity_id": ent,
                "domain": ent.split(".", 1)[0] if "." in ent else "sensor",
                "purpose": f"Shared room sub-meter attribution for {rr['name']}",
                "retention_policy": "billing_period_kwh_delta_only",
                "opt_in_owner_resident_id": None,
                "device_label": f"{rr['name']} sub-meter",
                "resident_name": None,
                "meter_kind": "energy_kwh",
                "attribution_pct_bps": 10000,
                "source": "room_submeter",
            }
        )

    priv_rows = conn.execute(
        """
        SELECT rps.resident_id, r.display_name AS resident_name,
               rps.presence_away_opt_in, rps.ha_person_entity_id,
               rps.submeter_attribution_opt_in, rps.ha_submeter_entity_ids_json
        FROM resident_privacy_settings rps
        JOIN residents r ON r.id = rps.resident_id
        WHERE r.house_id = 'default';
        """
    ).fetchall()
    for pr in priv_rows:
        rid = str(pr["resident_id"])
        rname = str(pr["resident_name"])
        if int(pr["presence_away_opt_in"]) == 1 and pr["ha_person_entity_id"]:
            ent = str(pr["ha_person_entity_id"])
            bindings.append(
                {
                    "entity_id": ent,
                    "domain": ent.split(".", 1)[0] if "." in ent else "person",
                    "purpose": "Coarse HOME/AWAY status for usage-only away-mode prompts",
                    "retention_policy": "coarse_home_away_only_no_gps",
                    "opt_in_owner_resident_id": rid,
                    "resident_name": rname,
                    "source": "presence_opt_in",
                }
            )
        if int(pr["submeter_attribution_opt_in"]) == 1:
            sub_list = json.loads(str(pr["ha_submeter_entity_ids_json"] or "[]"))
            for raw_ent in sub_list:
                ent = str(raw_ent)
                dedup_key = (rid, ent.strip().lower())
                if dedup_key in seen_resident_entities:
                    continue
                seen_resident_entities.add(dedup_key)
                bindings.append(
                    {
                        "entity_id": ent,
                        "domain": ent.split(".", 1)[0] if "." in ent else "sensor",
                        "purpose": "Opt-in personal circuit/smart-plug kWh attribution",
                        "retention_policy": "billing_period_kwh_delta_only",
                        "opt_in_owner_resident_id": rid,
                        "device_label": ent,
                        "resident_name": rname,
                        "meter_kind": "energy_kwh",
                        "attribution_pct_bps": 10000,
                        "source": "privacy_submeter",
                    }
                )

    return {"bindings": bindings}


def _load_or_init_privacy_row(conn: sqlite3.Connection, resident_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM resident_privacy_settings WHERE resident_id = ?;",
        (resident_id,),
    ).fetchone()
    if row is not None:
        return row  # type: ignore[no-any-return]
    now_iso = _utc_now_iso()
    conn.execute(
        """
        INSERT INTO resident_privacy_settings (
            resident_id, presence_away_opt_in, submeter_attribution_opt_in,
            updated_by_resident_id, updated_at
        ) VALUES (?, 0, 0, ?, ?);
        """,
        (resident_id, resident_id, now_iso),
    )
    created = conn.execute(
        "SELECT * FROM resident_privacy_settings WHERE resident_id = ?;",
        (resident_id,),
    ).fetchone()
    assert created is not None
    return created  # type: ignore[no-any-return]


def _row_to_privacy_dto(row: sqlite3.Row) -> ResidentPrivacySettingsDTO:
    sub_ids = json.loads(str(row["ha_submeter_entity_ids_json"] or "[]"))
    return ResidentPrivacySettingsDTO(
        resident_id=str(row["resident_id"]),
        presence_away_opt_in=bool(int(row["presence_away_opt_in"])),
        ha_person_entity_id=row["ha_person_entity_id"],
        presence_status=str(row["presence_status"]),
        away_since_date=row["away_since_date"],
        submeter_attribution_opt_in=bool(int(row["submeter_attribution_opt_in"])),
        ha_submeter_entity_ids=[str(x) for x in sub_ids] if isinstance(sub_ids, list) else [],
    )


@router.get("/api/v1/privacy/me", response_model=ResidentPrivacySettingsDTO)
def get_my_privacy_settings(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> ResidentPrivacySettingsDTO:
    with begin_immediate(conn):
        row = _load_or_init_privacy_row(conn, identity.resident_id)
    return _row_to_privacy_dto(row)


@router.patch("/api/v1/privacy/me", response_model=ResidentPrivacySettingsDTO)
def update_my_privacy_settings(
    body: ResidentPrivacySettingsUpdateDTO,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> ResidentPrivacySettingsDTO:
    """Strictly mutates ONLY the authenticated caller's own privacy opt-in flags."""
    updates = body.model_dump(exclude_unset=True)
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        _load_or_init_privacy_row(conn, identity.resident_id)
        if updates:
            set_clauses = ["updated_by_resident_id = ?", "updated_at = ?"]
            params: list[Any] = [identity.resident_id, now_iso]
            for k, v in updates.items():
                if k == "ha_submeter_entity_ids":
                    set_clauses.append("ha_submeter_entity_ids_json = ?")
                    params.append(json.dumps(list(v or [])))
                elif isinstance(v, bool):
                    set_clauses.append(f"{k} = ?")
                    params.append(1 if v else 0)
                else:
                    set_clauses.append(f"{k} = ?")
                    params.append(v)
            params.append(identity.resident_id)
            conn.execute(
                f"UPDATE resident_privacy_settings SET {', '.join(set_clauses)} WHERE resident_id = ?;",
                tuple(params),
            )
            with contextlib.suppress(VaultLockedError):
                audit.log_event(
                    conn,
                    actor_ha_user_id=identity.ha_user_id,
                    actor_resident_id=identity.resident_id,
                    actor_display_name=identity.display_name,
                    auth_channel=identity.auth_channel,
                    action="privacy.settings_updated",
                    entity_type="resident_privacy_settings",
                    entity_id=identity.resident_id,
                    diff=updates,
                    in_existing_transaction=True,
                )
        updated = conn.execute(
            "SELECT * FROM resident_privacy_settings WHERE resident_id = ?;",
            (identity.resident_id,),
        ).fetchone()
        assert updated is not None
        return _row_to_privacy_dto(updated)


# Silence unused ZoneInfo import if needed by future validation
_ = (ZoneInfo, ZoneInfoNotFoundError)
