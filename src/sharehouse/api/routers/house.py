"""House settings, rooms, and anti-surveillance self-only privacy router."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    require_admin,
    require_any_resident,
)
from sharehouse.db.engine import begin_immediate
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


@router.get("/api/v1/privacy/sensors")
def get_sensor_transparency_ledger(
    _identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    bindings: list[dict[str, Any]] = []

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
            }
        )

    priv_rows = conn.execute(
        """
        SELECT resident_id, presence_away_opt_in, ha_person_entity_id,
               submeter_attribution_opt_in, ha_submeter_entity_ids_json
        FROM resident_privacy_settings;
        """
    ).fetchall()
    for pr in priv_rows:
        rid = str(pr["resident_id"])
        if int(pr["presence_away_opt_in"]) == 1 and pr["ha_person_entity_id"]:
            ent = str(pr["ha_person_entity_id"])
            bindings.append(
                {
                    "entity_id": ent,
                    "domain": ent.split(".", 1)[0] if "." in ent else "person",
                    "purpose": "Coarse HOME/AWAY status for usage-only away-mode prompts",
                    "retention_policy": "coarse_home_away_only_no_gps",
                    "opt_in_owner_resident_id": rid,
                }
            )
        if int(pr["submeter_attribution_opt_in"]) == 1:
            sub_list = json.loads(str(pr["ha_submeter_entity_ids_json"] or "[]"))
            for ent in sub_list:
                bindings.append(
                    {
                        "entity_id": str(ent),
                        "domain": str(ent).split(".", 1)[0] if "." in str(ent) else "sensor",
                        "purpose": "Opt-in personal circuit/smart-plug kWh attribution",
                        "retention_policy": "billing_period_kwh_delta_only",
                        "opt_in_owner_resident_id": rid,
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
