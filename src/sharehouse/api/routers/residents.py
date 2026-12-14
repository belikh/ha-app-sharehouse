"""Residents lifecycle, occupancy onboarding pack & 6-step offboarding revocation routes."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_auth_cache,
    get_db_conn,
    get_service_registry,
    require_admin,
    require_any_resident,
)
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.schemas.common import (
    IsoDateStr,
    NonNegativeStrictInt64,
    RbacRole,
    UtcDateTimeStr,
)
from sharehouse.security.audit import AuditLogger
from sharehouse.security.auth_ingress import HaCoreAuthCache
from sharehouse.security.auth_portal import revoke_resident_sessions
from sharehouse.security.rbac import CallerIdentity
from sharehouse.security.vault import VaultLockedError

router = APIRouter(tags=["Residents"])

BondCustodianType = Literal["statutory_authority", "landlord_agent", "head_tenant_sublease"]


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _best_effort_audit(
    audit: AuditLogger,
    conn: sqlite3.Connection,
    *,
    identity: CallerIdentity,
    action: str,
    entity_type: str,
    entity_id: str,
    diff: dict[str, Any],
) -> None:
    with contextlib.suppress(VaultLockedError):
        audit.log_event(
            conn,
            actor_ha_user_id=identity.ha_user_id,
            actor_resident_id=identity.resident_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            diff=diff,
            in_existing_transaction=True,
        )


class OccupancyDTO(BaseModel):
    id: str
    room_id: str
    move_in_date: IsoDateStr
    move_out_date: IsoDateStr | None = None
    bond_amount_cents: NonNegativeStrictInt64
    bond_custodian: BondCustodianType
    bond_lodgement_ref: str | None = None
    prepaid_rent_cents: NonNegativeStrictInt64


class ResidentDTO(BaseModel):
    id: str
    ha_user_id: str | None = None
    display_name: str
    full_name: str
    email: str | None = None
    role: RbacRole
    is_active: bool
    expires_at: UtcDateTimeStr | None = None
    bank_sender_aliases: list[str] = Field(default_factory=list)
    calendar_color_hex: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    away_mode_active: bool = False
    occupancies: list[OccupancyDTO] = Field(default_factory=list)
    emergency_contact: dict[str, Any] | None = None


class ResidentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ha_user_id: str | None = None
    display_name: str = Field(min_length=1, max_length=120)
    full_name: str = Field(min_length=1, max_length=200)
    email: EmailStr | None = None
    role: RbacRole
    expires_at: UtcDateTimeStr | None = None
    room_id: str
    move_in_date: IsoDateStr
    bond_amount_cents: NonNegativeStrictInt64 = 0
    bond_custodian: BondCustodianType = "statutory_authority"
    prepaid_rent_cents: NonNegativeStrictInt64 = 0
    calendar_color_hex: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")


class ResidentUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    role: RbacRole | None = None
    expires_at: UtcDateTimeStr | None = None
    bank_sender_aliases: list[str] | None = None
    calendar_color_hex: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    away_mode_active: bool | None = None
    away_from: IsoDateStr | None = None
    away_until: IsoDateStr | None = None


class RevocationChecklist(BaseModel):
    ha_user_removed: bool = False
    external_sessions_revoked: bool = True
    smart_lock_revoked: bool = False
    wifi_rotated: bool = False
    bank_authority_updated: bool = False
    keys_returned: bool = False


class OffboardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    move_out_date: IsoDateStr
    revocation_checklist: RevocationChecklist = Field(default_factory=RevocationChecklist)


def _load_resident_dto(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    include_emergency: bool,
) -> ResidentDTO:
    rid = str(row["id"])
    occ_rows = conn.execute(
        "SELECT * FROM occupancies WHERE resident_id = ? ORDER BY move_in_date ASC;",
        (rid,),
    ).fetchall()
    occupancies = [
        OccupancyDTO(
            id=str(o["id"]),
            room_id=str(o["room_id"]),
            move_in_date=str(o["move_in_date"]),
            move_out_date=o["move_out_date"],
            bond_amount_cents=int(o["bond_amount_cents"]),
            bond_custodian=o["bond_custodian"],
            bond_lodgement_ref=o["bond_lodgement_ref"],
            prepaid_rent_cents=int(o["prepaid_rent_cents"]),
        )
        for o in occ_rows
    ]
    emergency: dict[str, Any] | None = None
    if include_emergency and row["emergency_contact_json"]:
        with contextlib.suppress(ValueError):
            emergency = json.loads(str(row["emergency_contact_json"]))
    return ResidentDTO(
        id=rid,
        ha_user_id=row["ha_user_id"],
        display_name=str(row["display_name"]),
        full_name=str(row["full_name"]),
        email=row["email"],
        role=row["role"],
        is_active=bool(int(row["is_active"])),
        expires_at=row["expires_at"],
        bank_sender_aliases=json.loads(str(row["bank_sender_aliases_json"] or "[]")),
        calendar_color_hex=row["calendar_color_hex"],
        away_mode_active=bool(int(row["away_mode_active"])),
        occupancies=occupancies,
        emergency_contact=emergency,
    )


@router.get("/api/v1/residents", response_model=list[ResidentDTO])
def list_residents(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[ResidentDTO]:
    if identity.role in {"guest", "former_tenant"}:
        raise ApiError(403, "forbidden_role", "Guests and former tenants cannot list all residents")
    rows = conn.execute(
        "SELECT * FROM residents WHERE house_id = 'default' ORDER BY created_at ASC, id ASC;"
    ).fetchall()
    return [
        _load_resident_dto(
            conn,
            r,
            include_emergency=(identity.role == "admin" or str(r["id"]) == identity.resident_id),
        )
        for r in rows
    ]


@router.post("/api/v1/residents", response_model=ResidentDTO, status_code=201)
def create_resident(
    body: ResidentCreateRequest,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> ResidentDTO:
    now_iso = _utc_now_iso()
    res_id = f"res_{uuid.uuid4().hex[:16]}"
    occ_id = f"occ_{uuid.uuid4().hex[:16]}"

    with begin_immediate(conn):
        room = conn.execute(
            "SELECT id FROM rooms WHERE id = ? AND house_id = 'default';",
            (body.room_id,),
        ).fetchone()
        if room is None:
            raise ApiError(400, "room_not_found", f"Room {body.room_id!r} not found")

        if body.ha_user_id:
            dup_ha = conn.execute(
                "SELECT id FROM residents WHERE ha_user_id = ?;", (body.ha_user_id,)
            ).fetchone()
            if dup_ha is not None:
                raise ApiError(409, "duplicate_ha_user", "ha_user_id is already linked")

        if body.email:
            dup_em = conn.execute(
                "SELECT id FROM residents WHERE lower(email) = lower(?);", (str(body.email),)
            ).fetchone()
            if dup_em is not None:
                raise ApiError(409, "duplicate_email", "Email is already registered")

        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name, email, role,
                is_active, expires_at, calendar_color_hex, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, 1, ?, ?, ?, ?);
            """,
            (
                res_id,
                body.ha_user_id,
                body.display_name,
                body.full_name,
                str(body.email) if body.email else None,
                body.role,
                body.expires_at,
                body.calendar_color_hex,
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            """
            INSERT INTO resident_privacy_settings (
                resident_id, presence_away_opt_in, submeter_attribution_opt_in,
                updated_by_resident_id, updated_at
            ) VALUES (?, 0, 0, ?, ?);
            """,
            (res_id, identity.resident_id, now_iso),
        )
        conn.execute(
            """
            INSERT INTO occupancies (
                id, house_id, resident_id, room_id, move_in_date,
                bond_amount_cents, bond_custodian, prepaid_rent_cents,
                created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                occ_id,
                res_id,
                body.room_id,
                body.move_in_date,
                body.bond_amount_cents,
                body.bond_custodian,
                body.prepaid_rent_cents,
                now_iso,
                now_iso,
            ),
        )
        _best_effort_audit(
            audit,
            conn,
            identity=identity,
            action="resident.onboarded",
            entity_type="resident",
            entity_id=res_id,
            diff={"role": body.role, "room_id": body.room_id, "move_in_date": body.move_in_date},
        )
        row = conn.execute("SELECT * FROM residents WHERE id = ?;", (res_id,)).fetchone()
        assert row is not None
        dto = _load_resident_dto(conn, row, include_emergency=True)

    mqtt_bridge = registry.extra.get("mqtt_bridge")
    if mqtt_bridge is not None and getattr(mqtt_bridge, "is_connected", False):
        mqtt_bridge.publish_all_discovery_and_state(conn)
    return dto


@router.get("/api/v1/residents/{resident_id}", response_model=ResidentDTO)
def get_resident(
    resident_id: str,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> ResidentDTO:
    if identity.role in {"guest", "former_tenant"} and identity.resident_id != resident_id:
        raise ApiError(403, "forbidden", "Cannot view other residents")
    row = conn.execute("SELECT * FROM residents WHERE id = ?;", (resident_id,)).fetchone()
    if row is None:
        raise ApiError(404, "resident_not_found", f"Resident {resident_id!r} not found")
    return _load_resident_dto(
        conn,
        row,
        include_emergency=(identity.role == "admin" or identity.resident_id == resident_id),
    )


@router.patch("/api/v1/residents/{resident_id}", response_model=ResidentDTO)
def update_resident(
    resident_id: str,
    body: ResidentUpdateRequest,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    auth_cache: HaCoreAuthCache = Depends(get_auth_cache),
    audit: AuditLogger = Depends(get_audit_logger),
) -> ResidentDTO:
    is_admin = identity.role == "admin"
    is_self = identity.resident_id == resident_id
    if not is_admin and not is_self:
        raise ApiError(403, "forbidden", "Only admin or self may update resident profile")
    if identity.role in {"guest", "former_tenant"}:
        raise ApiError(403, "forbidden_role", "Guests and former tenants cannot update profiles")

    patch = body.model_dump(exclude_unset=True)
    if not is_admin and ("role" in patch or "expires_at" in patch):
        raise ApiError(403, "forbidden", "Only admin may modify role or guest expiry")

    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        existing = conn.execute("SELECT * FROM residents WHERE id = ?;", (resident_id,)).fetchone()
        if existing is None:
            raise ApiError(404, "resident_not_found", f"Resident {resident_id!r} not found")

        updates: list[str] = []
        params: list[Any] = []
        for field in (
            "display_name",
            "role",
            "expires_at",
            "calendar_color_hex",
            "away_from",
            "away_until",
        ):
            if field in patch:
                updates.append(f"{field} = ?")
                params.append(patch[field])
        if "bank_sender_aliases" in patch:
            updates.append("bank_sender_aliases_json = ?")
            params.append(json.dumps(patch["bank_sender_aliases"]))
        if "away_mode_active" in patch:
            updates.append("away_mode_active = ?")
            params.append(1 if patch["away_mode_active"] else 0)

        if updates:
            updates.append("updated_at = ?")
            params.append(now_iso)
            params.append(resident_id)
            conn.execute(
                f"UPDATE residents SET {', '.join(updates)} WHERE id = ?;",
                tuple(params),
            )

        if "role" in patch and existing["ha_user_id"]:
            auth_cache.invalidate(str(existing["ha_user_id"]))

        _best_effort_audit(
            audit,
            conn,
            identity=identity,
            action="resident.updated",
            entity_type="resident",
            entity_id=resident_id,
            diff=patch,
        )
        updated = conn.execute("SELECT * FROM residents WHERE id = ?;", (resident_id,)).fetchone()
        assert updated is not None
        return _load_resident_dto(conn, updated, include_emergency=(is_admin or is_self))


def _render_onboarding_pdf_sync(pack: dict[str, Any]) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    _w, height = A4
    y = height - 20 * mm

    def _line(text: str, bold: bool = False, size: int = 10, step: float = 6 * mm) -> None:
        nonlocal y
        c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
        c.drawString(18 * mm, y, text[:110])
        y -= step

    _line(f"Welcome to {pack['house_name']} — Onboarding Pack", bold=True, size=14, step=8 * mm)
    _line(f"Resident: {pack['display_name']} ({pack['resident_id']})")
    _line(f"Wi-Fi SSID: {pack.get('wifi_ssid') or 'Ask house admin'}")
    _line(f"House PayID: {pack.get('house_payid_value') or 'Not set'}")
    _line(f"Osko Memo Prefix: {pack['osko_memo_prefix']}")
    _line(f"Bin Schedule: {', '.join(pack.get('bin_schedule', [])) or 'None configured'}")
    _line(f"House Rules: {pack.get('house_rules_title') or 'Standard House Rules'}")
    c.showPage()
    c.save()
    return buf.getvalue()


@router.get("/api/v1/residents/{resident_id}/onboarding-pack")
async def get_resident_onboarding_pack(
    resident_id: str,
    format: Literal["json", "pdf"] = Query(default="json"),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> Response:
    if identity.role != "admin" and identity.resident_id != resident_id:
        raise ApiError(403, "forbidden", "Cannot access another resident's onboarding pack")

    res = conn.execute("SELECT * FROM residents WHERE id = ?;", (resident_id,)).fetchone()
    if res is None:
        raise ApiError(404, "resident_not_found", f"Resident {resident_id!r} not found")

    hs = conn.execute("SELECT * FROM house_settings WHERE house_id = 'default';").fetchone()
    house_name = str(hs["house_name"]) if hs else "ShareHouse"
    wifi_ssid = hs["wifi_ssid"] if hs else None
    house_payid_value = hs["house_payid_value"] if hs else None
    bins = json.loads(str(hs["bin_schedule_json"] or "[]")) if hs else []

    rules = conn.execute(
        "SELECT title, version FROM house_rules WHERE house_id = 'default' AND is_current = 1 LIMIT 1;"
    ).fetchone()
    ym = datetime.now(UTC).strftime("%Y-%m")
    pack: dict[str, Any] = {
        "resident_id": resident_id,
        "display_name": str(res["display_name"]),
        "house_name": house_name,
        "wifi_ssid": wifi_ssid,
        "osko_memo_prefix": f"SH-{ym}",
        "house_payid_value": house_payid_value,
        "bin_schedule": bins,
        "house_rules_title": str(rules["title"]) if rules else None,
        "house_rules_version": int(rules["version"]) if rules else None,
    }

    if format == "pdf":
        if registry.pdf_renderer is not None:
            pdf_bytes = await registry.pdf_renderer.render_onboarding_pack_pdf(pack)
        else:
            async with registry.ocr_pdf_semaphore:
                pdf_bytes = await asyncio.to_thread(_render_onboarding_pdf_sync, pack)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="onboarding-{resident_id}.pdf"',
                "Cache-Control": "private, no-store",
            },
        )

    return Response(
        content=json.dumps(pack),
        media_type="application/json",
    )


@router.post("/api/v1/residents/{resident_id}/offboard", response_model=ResidentDTO)
def offboard_resident(
    resident_id: str,
    body: OffboardRequest,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    auth_cache: HaCoreAuthCache = Depends(get_auth_cache),
    audit: AuditLogger = Depends(get_audit_logger),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> ResidentDTO:
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        res = conn.execute("SELECT * FROM residents WHERE id = ?;", (resident_id,)).fetchone()
        if res is None:
            raise ApiError(404, "resident_not_found", f"Resident {resident_id!r} not found")

        conn.execute(
            """
            UPDATE occupancies
               SET move_out_date = ?, updated_at = ?
             WHERE resident_id = ? AND move_out_date IS NULL;
            """,
            (body.move_out_date, now_iso, resident_id),
        )
        conn.execute(
            """
            UPDATE residents
               SET role = 'former_tenant', updated_at = ?
             WHERE id = ?;
            """,
            (now_iso, resident_id),
        )
        revoked_sessions = revoke_resident_sessions(conn, resident_id)
        conn.execute(
            """
            UPDATE resident_invites
               SET revoked_at = ?
             WHERE resident_id = ? AND used_at IS NULL AND revoked_at IS NULL;
            """,
            (now_iso, resident_id),
        )
        conn.execute(
            """
            UPDATE resident_privacy_settings
               SET presence_away_opt_in = 0,
                   ha_person_entity_id = NULL,
                   submeter_attribution_opt_in = 0,
                   ha_submeter_entity_ids_json = '[]',
                   updated_by_resident_id = ?,
                   updated_at = ?
             WHERE resident_id = ?;
            """,
            (identity.resident_id, now_iso, resident_id),
        )
        conn.execute(
            """
            UPDATE resident_power_meters
               SET is_active = 0,
                   updated_at = ?
             WHERE resident_id = ? AND is_active = 1;
            """,
            (now_iso, resident_id),
        )
        if res["ha_user_id"]:
            auth_cache.invalidate(str(res["ha_user_id"]))

        _best_effort_audit(
            audit,
            conn,
            identity=identity,
            action="resident.offboarded",
            entity_type="resident",
            entity_id=resident_id,
            diff={
                "move_out_date": body.move_out_date,
                "revoked_sessions": revoked_sessions,
                "revocation_checklist": body.revocation_checklist.model_dump(),
            },
        )
        updated = conn.execute("SELECT * FROM residents WHERE id = ?;", (resident_id,)).fetchone()
        assert updated is not None
        dto = _load_resident_dto(conn, updated, include_emergency=True)

    mqtt_bridge = registry.extra.get("mqtt_bridge")
    if mqtt_bridge is not None:
        mqtt_bridge.remove_resident_entities(resident_id)
    return dto
