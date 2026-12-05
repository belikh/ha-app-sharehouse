"""Move-Out Final Settlement preview, atomic finalization & ReportLab PDF router."""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    get_runtime_options,
    get_service_registry,
    require_admin,
    require_any_resident,
)
from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.ledger.service import LedgerService
from sharehouse.ledger.settlement_pdf import (
    PdfRenderer,
    SettlementCalculation,
    calculate_move_out_settlement,
)
from sharehouse.schemas.common import IsoDateStr, NonNegativeStrictInt64
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import CallerIdentity
from sharehouse.security.vault import VaultLockedError

router = APIRouter(tags=["Settlements"])


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class SettlementPreviewRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    move_out_date: IsoDateStr
    utility_mode: str = "final_clean_break"
    bond_deductions_cents: NonNegativeStrictInt64 = 0


def _calc_to_dto(
    calc: SettlementCalculation,
    *,
    settlement_id: str = "preview",
    status: str = "DRAFT",
) -> dict[str, Any]:
    return {
        "id": settlement_id,
        "resident_id": calc.resident_id,
        "move_out_date": calc.move_out_date,
        "currency": calc.currency,
        "settlement_mode": calc.settlement_mode,
        "bond_custodian": calc.bond_custodian,
        "open_receivable_cents": calc.open_receivable_cents,
        "prorated_final_rent_cents": calc.prorated_final_rent_cents,
        "prepaid_rent_refund_cents": calc.prepaid_rent_refund_cents,
        "accrued_utility_cents": calc.accrued_utility_cents,
        "holdback_buffer_cents": calc.holdback_buffer_cents,
        "kitty_refund_cents": calc.kitty_refund_cents,
        "bond_held_cents": calc.bond_held_cents,
        "cash_bond_refund_cents": calc.cash_bond_refund_cents,
        "net_cash_to_resident_cents": calc.net_cash_to_resident_cents,
        "osko_settlement_memo": calc.osko_settlement_memo,
        "status": status,
    }


def _row_to_settlement_dto(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "resident_id": str(row["resident_id"]),
        "move_out_date": str(row["move_out_date"]),
        "currency": str(row["currency"]),
        "settlement_mode": str(row["settlement_mode"]),
        "bond_custodian": str(row["bond_custodian"]),
        "open_receivable_cents": int(row["open_receivable_cents"]),
        "prorated_final_rent_cents": int(row["prorated_final_rent_cents"]),
        "prepaid_rent_refund_cents": int(row["prepaid_rent_refund_cents"]),
        "accrued_utility_cents": int(row["accrued_utility_cents"]),
        "holdback_buffer_cents": int(row["holdback_buffer_cents"]),
        "kitty_refund_cents": int(row["kitty_refund_cents"]),
        "bond_held_cents": int(row["bond_held_cents"]),
        "cash_bond_refund_cents": int(row["cash_bond_refund_cents"]),
        "net_cash_to_resident_cents": int(row["net_cash_to_resident_cents"]),
        "osko_settlement_memo": row["osko_settlement_memo"],
        "status": str(row["status"]),
    }


@router.post("/api/v1/settlements/{resident_id}/preview")
def preview_move_out_settlement(
    resident_id: str,
    body: SettlementPreviewRequestDTO,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> dict[str, Any]:
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot preview move-out settlements")
    if identity.role != "admin" and identity.resident_id != resident_id:
        raise ApiError(403, "forbidden", "Residents may only preview their own settlement")
    if body.utility_mode not in ("final_clean_break", "holdback_and_trueup"):
        raise ApiError(400, "invalid_utility_mode", "Invalid settlement utility_mode")

    try:
        calc = calculate_move_out_settlement(
            conn,
            resident_id=resident_id,
            move_out_date=body.move_out_date,
            utility_mode=body.utility_mode,
            bond_deductions_cents=body.bond_deductions_cents,
        )
    except ValueError as exc:
        raise ApiError(404, "settlement_target_not_found", str(exc)) from exc
    return _calc_to_dto(calc)


@router.post("/api/v1/settlements/{resident_id}/finalize", status_code=201)
async def finalize_move_out_settlement(
    resident_id: str,
    body: SettlementPreviewRequestDTO,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
    registry: ServiceRegistry = Depends(get_service_registry),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    if body.utility_mode not in ("final_clean_break", "holdback_and_trueup"):
        raise ApiError(400, "invalid_utility_mode", "Invalid settlement utility_mode")

    try:
        calc = calculate_move_out_settlement(
            conn,
            resident_id=resident_id,
            move_out_date=body.move_out_date,
            utility_mode=body.utility_mode,
            bond_deductions_cents=body.bond_deductions_cents,
        )
    except ValueError as exc:
        raise ApiError(404, "settlement_target_not_found", str(exc)) from exc

    settlement_id = f"stl_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    final_status = (
        "HOLDING_UTILITY_TRUEUP" if body.utility_mode == "holdback_and_trueup" else "SETTLED"
    )

    existing_pre = conn.execute(
        """
        SELECT id FROM move_out_settlements
        WHERE resident_id = ? AND status IN ('SETTLED', 'HOLDING_UTILITY_TRUEUP');
        """,
        (resident_id,),
    ).fetchone()
    if existing_pre is not None:
        raise ApiError(
            409,
            "settlement_already_finalized",
            f"Resident {resident_id!r} already has an active finalized settlement",
        )

    # Render archival ReportLab PDF under shared Semaphore(1) in memory first
    renderer = (
        registry.pdf_renderer
        if registry.pdf_renderer is not None
        else PdfRenderer(semaphore=registry.ocr_pdf_semaphore)
    )
    pdf_payload = {
        **_calc_to_dto(calc, settlement_id=settlement_id, status=final_status),
        "bond_deductions_cents": calc.bond_deductions_cents,
        "full_name": calc.full_name,
    }
    pdf_bytes = await renderer.render_settlement_pdf(pdf_payload)
    pdf_sha256 = hashlib.sha256(pdf_bytes).hexdigest()

    rel_path = f"settlements/{settlement_id}.pdf"
    dest_path: Path = options.resolved_attachments_dir / rel_path

    ledger = (
        registry.ledger
        if isinstance(registry.ledger, LedgerService)
        else LedgerService(registry=registry)
    )

    with begin_immediate(conn):
        existing = conn.execute(
            """
            SELECT id FROM move_out_settlements
            WHERE resident_id = ? AND status IN ('SETTLED', 'HOLDING_UTILITY_TRUEUP');
            """,
            (resident_id,),
        ).fetchone()
        if existing is not None:
            raise ApiError(
                409,
                "settlement_already_finalized",
                f"Resident {resident_id!r} already has an active finalized settlement",
            )

        entry_id = ledger.post_move_out_settlement(
            conn,
            settlement_id=settlement_id,
            resident_id=resident_id,
            house_id=calc.house_id,
            currency=calc.currency,
            effective_date=body.move_out_date,
            prorated_final_rent_cents=calc.prorated_final_rent_cents,
            prepaid_rent_refund_cents=calc.prepaid_rent_refund_cents,
            accrued_utility_cents=calc.accrued_utility_cents,
            holdback_buffer_cents=calc.holdback_buffer_cents,
            kitty_refund_cents=calc.kitty_refund_cents,
            cash_bond_refund_cents=calc.cash_bond_refund_cents,
            bond_deductions_cents=calc.bond_deductions_cents,
            settlement_mode=body.utility_mode,
            net_cash_to_resident_cents=calc.net_cash_to_resident_cents,
            actor_user_id=identity.ha_user_id or identity.resident_id,
            auth_channel=identity.auth_channel,
            idempotency_key=f"settlement:{settlement_id}",
            in_existing_transaction=True,
        )

        conn.execute(
            """
            INSERT INTO move_out_settlements (
                id, house_id, resident_id, occupancy_id, move_out_date, currency,
                settlement_mode, bond_custodian, open_receivable_cents,
                prorated_final_rent_cents, prepaid_rent_refund_cents, accrued_utility_cents,
                holdback_buffer_cents, kitty_refund_cents, bond_held_cents,
                bond_deductions_cents, cash_bond_refund_cents, net_cash_to_resident_cents,
                osko_settlement_memo, pdf_storage_rel_path, pdf_sha256,
                status, journal_entry_id, confirmed_by_resident_id, settled_at,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                settlement_id,
                calc.house_id,
                resident_id,
                calc.occupancy_id,
                body.move_out_date,
                calc.currency,
                body.utility_mode,
                calc.bond_custodian,
                calc.open_receivable_cents,
                calc.prorated_final_rent_cents,
                calc.prepaid_rent_refund_cents,
                calc.accrued_utility_cents,
                calc.holdback_buffer_cents,
                calc.kitty_refund_cents,
                calc.bond_held_cents,
                calc.bond_deductions_cents,
                calc.cash_bond_refund_cents,
                calc.net_cash_to_resident_cents,
                calc.osko_settlement_memo,
                rel_path,
                pdf_sha256,
                final_status,
                entry_id or None,
                identity.resident_id,
                now_iso if final_status == "SETTLED" else None,
                now_iso,
                now_iso,
            ),
        )

        # Close occupancy and transition member -> former_tenant
        conn.execute(
            """
            UPDATE occupancies
               SET move_out_date = COALESCE(move_out_date, ?), updated_at = ?
             WHERE id = ?;
            """,
            (body.move_out_date, now_iso, calc.occupancy_id),
        )
        conn.execute(
            """
            UPDATE residents
               SET role = CASE WHEN role = 'admin' THEN 'admin' ELSE 'former_tenant' END,
                   updated_at = ?
             WHERE id = ?;
            """,
            (now_iso, resident_id),
        )

        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="settlement.pdf_archived",
                entity_type="move_out_settlement",
                entity_id=settlement_id,
                diff={
                    "resident_id": resident_id,
                    "pdf_sha256": pdf_sha256,
                    "net_cash_to_resident_cents": calc.net_cash_to_resident_cents,
                    "cash_bond_refund_cents": calc.cash_bond_refund_cents,
                },
                in_existing_transaction=True,
            )

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(pdf_bytes)

        row = conn.execute(
            "SELECT * FROM move_out_settlements WHERE id = ?;", (settlement_id,)
        ).fetchone()
        assert row is not None
        return _row_to_settlement_dto(row)


@router.get("/api/v1/settlements/{settlement_id}/pdf")
async def get_move_out_settlement_pdf(
    settlement_id: str,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> Response:
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot download settlement PDFs")

    row = conn.execute(
        """
        SELECT ms.*, r.full_name
        FROM move_out_settlements ms
        JOIN residents r ON r.id = ms.resident_id
        WHERE ms.id = ?;
        """,
        (settlement_id,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "settlement_not_found", f"Settlement {settlement_id!r} not found")

    if identity.role != "admin" and str(row["resident_id"]) != identity.resident_id:
        raise ApiError(403, "forbidden", "Cannot download another resident's settlement PDF")

    rel_path = row["pdf_storage_rel_path"]
    if rel_path:
        base_dir = options.resolved_attachments_dir.resolve()
        candidate = (base_dir / str(rel_path)).resolve()
        if candidate.is_relative_to(base_dir) and candidate.is_file():
            pdf_bytes = candidate.read_bytes()
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f'attachment; filename="settlement-{settlement_id}.pdf"'
                },
            )

    renderer = (
        registry.pdf_renderer
        if registry.pdf_renderer is not None
        else PdfRenderer(semaphore=registry.ocr_pdf_semaphore)
    )
    pdf_bytes = await renderer.render_settlement_pdf(
        {
            **_row_to_settlement_dto(row),
            "bond_deductions_cents": int(row["bond_deductions_cents"]),
            "full_name": row["full_name"],
        }
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="settlement-{settlement_id}.pdf"'},
    )
