"""Maintenance ticket tracker, photo timeline & ReportLab Landlord Escalation PDF packet."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sharehouse.config import RuntimeOptions
from sharehouse.contracts import PdfRendererProtocol
from sharehouse.db.engine import begin_immediate
from sharehouse.security.audit import AuditLogger
from sharehouse.security.vault import VaultLockedError


class MaintenanceError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_ticket(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "description": str(row["description"]),
        "category": str(row["category"]),
        "location": str(row["location"]),
        "severity": str(row["severity"]),
        "status": str(row["status"]),
        "reported_by_resident_id": str(row["reported_by_resident_id"]),
        "timeline": json.loads(str(row["timeline_json"] or "[]")),
        "landlord_notified_at": row["landlord_notified_at"],
        "tradie_scheduled_at": row["tradie_scheduled_at"],
        "resolved_at": row["resolved_at"],
        "created_at": str(row["created_at"]),
    }


def _best_effort_audit(
    audit: AuditLogger | None,
    conn: sqlite3.Connection,
    *,
    actor_ha_user_id: str | None,
    actor_resident_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    action: str,
    entity_type: str,
    entity_id: str,
    diff: dict[str, Any],
) -> None:
    if audit is None:
        return
    with contextlib.suppress(VaultLockedError):
        audit.log_event(
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=actor_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,  # type: ignore[arg-type]
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            diff=diff,
            in_existing_transaction=True,
        )


def list_tickets(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM maintenance_tickets ORDER BY created_at DESC, id ASC;"
    ).fetchall()
    return [_row_to_ticket(r) for r in rows]


def create_ticket(
    conn: sqlite3.Connection,
    *,
    title: str,
    description: str,
    category: str,
    location: str,
    severity: str,
    reported_by_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    ticket_id = f"maint_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()
    initial_entry = {
        "id": f"mte_{uuid.uuid4().hex[:12]}",
        "note": f"Issue reported: {title}",
        "author_resident_id": reported_by_resident_id,
        "photo_attachment_id": None,
        "created_at": now_iso,
    }
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO maintenance_tickets (
                id, house_id, reported_by_resident_id, title, description,
                category, location, severity, status, timeline_json,
                created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, ?, ?, ?, 'REPORTED', ?, ?, ?);
            """,
            (
                ticket_id,
                reported_by_resident_id,
                title,
                description,
                category,
                location,
                severity,
                json.dumps([initial_entry]),
                now_iso,
                now_iso,
            ),
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=reported_by_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="maintenance.created",
            entity_type="maintenance_ticket",
            entity_id=ticket_id,
            diff={"title": title, "category": category, "severity": severity},
        )
        row = conn.execute(
            "SELECT * FROM maintenance_tickets WHERE id = ?;", (ticket_id,)
        ).fetchone()
        assert row is not None
        return _row_to_ticket(row)


def update_ticket(
    conn: sqlite3.Connection,
    *,
    ticket_id: str,
    patch: dict[str, Any],
    actor_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    with begin_immediate(conn):
        row = conn.execute(
            "SELECT * FROM maintenance_tickets WHERE id = ?;", (ticket_id,)
        ).fetchone()
        if row is None:
            raise MaintenanceError(404, "ticket_not_found", f"Ticket {ticket_id!r} not found")

        updates: list[str] = []
        params: list[Any] = []
        for field in ("status", "severity", "tradie_scheduled_at"):
            if field in patch:
                updates.append(f"{field} = ?")
                params.append(patch[field])
        if patch.get("status") == "LANDLORD_NOTIFIED" and row["landlord_notified_at"] is None:
            updates.append("landlord_notified_at = ?")
            params.append(now_iso)
        if patch.get("status") in {"RESOLVED", "CLOSED"} and row["resolved_at"] is None:
            updates.append("resolved_at = ?")
            params.append(now_iso)

        if updates:
            updates.append("updated_at = ?")
            params.append(now_iso)
            params.append(ticket_id)
            conn.execute(
                f"UPDATE maintenance_tickets SET {', '.join(updates)} WHERE id = ?;",
                tuple(params),
            )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=actor_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="maintenance.updated",
            entity_type="maintenance_ticket",
            entity_id=ticket_id,
            diff=patch,
        )
        updated = conn.execute(
            "SELECT * FROM maintenance_tickets WHERE id = ?;", (ticket_id,)
        ).fetchone()
        assert updated is not None
        return _row_to_ticket(updated)


def _detect_image_mime(raw: bytes, filename: str) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"%PDF-"):
        return "application/pdf"
    if filename.lower().endswith(".png"):
        return "image/png"
    if filename.lower().endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    return "application/octet-stream"


def add_ticket_entry(
    conn: sqlite3.Connection,
    *,
    ticket_id: str,
    note: str,
    photo_bytes: bytes | None,
    photo_filename: str | None,
    options: RuntimeOptions,
    actor_resident_id: str,
    actor_ha_user_id: str | None,
    actor_display_name: str,
    auth_channel: str,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    now_iso = _utc_now_iso()
    attachment_id: str | None = None

    with begin_immediate(conn):
        row = conn.execute(
            "SELECT * FROM maintenance_tickets WHERE id = ?;", (ticket_id,)
        ).fetchone()
        if row is None:
            raise MaintenanceError(404, "ticket_not_found", f"Ticket {ticket_id!r} not found")

        if photo_bytes:
            attachment_id = f"att_{uuid.uuid4().hex[:16]}"
            safe_name = Path(photo_filename or "photo.jpg").name
            rel_path = f"maintenance/{ticket_id}/{attachment_id}_{safe_name}"
            dest = options.resolved_attachments_dir / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(photo_bytes)
            sha = hashlib.sha256(photo_bytes).hexdigest()
            mime = _detect_image_mime(photo_bytes, safe_name)
            conn.execute(
                """
                INSERT INTO bill_attachments (
                    id, uploaded_by_resident_id, filename, detected_mime_type,
                    byte_size, content_sha256, storage_rel_path,
                    is_encrypted_pdf, unlock_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'NOT_ENCRYPTED', ?);
                """,
                (
                    attachment_id,
                    actor_resident_id,
                    safe_name,
                    mime,
                    len(photo_bytes),
                    sha,
                    rel_path,
                    now_iso,
                ),
            )

        timeline = json.loads(str(row["timeline_json"] or "[]"))
        entry = {
            "id": f"mte_{uuid.uuid4().hex[:12]}",
            "note": note,
            "author_resident_id": actor_resident_id,
            "photo_attachment_id": attachment_id,
            "created_at": now_iso,
        }
        timeline.append(entry)
        conn.execute(
            "UPDATE maintenance_tickets SET timeline_json = ?, updated_at = ? WHERE id = ?;",
            (json.dumps(timeline), now_iso, ticket_id),
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=actor_ha_user_id,
            actor_resident_id=actor_resident_id,
            actor_display_name=actor_display_name,
            auth_channel=auth_channel,
            action="maintenance.entry_added",
            entity_type="maintenance_ticket",
            entity_id=ticket_id,
            diff={"entry_id": entry["id"], "has_photo": attachment_id is not None},
        )
        updated = conn.execute(
            "SELECT * FROM maintenance_tickets WHERE id = ?;", (ticket_id,)
        ).fetchone()
        assert updated is not None
        return _row_to_ticket(updated)


def _render_maintenance_pdf_sync(packet_data: dict[str, Any]) -> bytes:
    """Render archival Landlord Escalation PDF using ReportLab (BSD-3-Clause)."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    y = height - 20 * mm

    def _draw_line(
        text: str, *, bold: bool = False, size: int = 10, step: float = 5.5 * mm
    ) -> None:
        nonlocal y
        if y < 25 * mm:
            c.showPage()
            y = height - 20 * mm
        c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
        c.drawString(18 * mm, y, text[:110])
        y -= step

    _draw_line(
        "ShareHouse — Landlord / Property Manager Maintenance Packet",
        bold=True,
        size=14,
        step=8 * mm,
    )
    _draw_line(
        f"Property: {packet_data.get('house_name', 'ShareHouse')} "
        f"({packet_data.get('property_address') or 'Address on file'})"
    )
    _draw_line(
        f"Landlord / PM: {packet_data.get('landlord_name') or 'N/A'} "
        f"({packet_data.get('landlord_email') or 'N/A'})"
    )
    _draw_line(f"Generated UTC: {packet_data.get('generated_at', _utc_now_iso())}", step=8 * mm)

    ticket = packet_data["ticket"]
    _draw_line(f"Ticket ID: {ticket['id']}", bold=True)
    _draw_line(f"Title: {ticket['title']}", bold=True)
    _draw_line(
        f"Category: {ticket['category']} | Location: {ticket['location']} | "
        f"Severity: {ticket['severity']} | Status: {ticket['status']}"
    )
    _draw_line(f"Reported At: {ticket['created_at']}")
    _draw_line("Description:", bold=True)
    for chunk_start in range(0, len(ticket["description"]), 95):
        _draw_line(f"  {ticket['description'][chunk_start : chunk_start + 95]}")

    y -= 3 * mm
    _draw_line("Chronological Timeline & Evidence:", bold=True, size=11, step=7 * mm)
    photo_paths: dict[str, Path] = packet_data.get("photo_paths") or {}

    for item in ticket.get("timeline", []):
        _draw_line(f"[{item['created_at']}] ({item['author_resident_id']}): {item['note']}")
        att_id = item.get("photo_attachment_id")
        if att_id and att_id in photo_paths:
            p = photo_paths[att_id]
            if p.is_file():
                try:
                    if y < 70 * mm:
                        c.showPage()
                        y = height - 20 * mm
                    img = ImageReader(str(p))
                    c.drawImage(
                        img,
                        22 * mm,
                        y - 42 * mm,
                        width=60 * mm,
                        height=40 * mm,
                        preserveAspectRatio=True,
                    )
                    y -= 46 * mm
                except Exception:
                    _draw_line(f"  [Photo attachment {att_id}: {p.name}]")

    c.showPage()
    c.save()
    return buf.getvalue()


async def generate_landlord_packet_pdf(
    conn: sqlite3.Connection,
    *,
    ticket_id: str,
    options: RuntimeOptions,
    pdf_renderer: PdfRendererProtocol | None = None,
    semaphore: asyncio.Semaphore | None = None,
) -> bytes:
    row = conn.execute("SELECT * FROM maintenance_tickets WHERE id = ?;", (ticket_id,)).fetchone()
    if row is None:
        raise MaintenanceError(404, "ticket_not_found", f"Ticket {ticket_id!r} not found")
    ticket = _row_to_ticket(row)

    hs = conn.execute(
        """
        SELECT house_name, property_address, landlord_name, landlord_email, property_manager_agency
        FROM house_settings WHERE house_id = 'default';
        """
    ).fetchone()

    photo_paths: dict[str, Path] = {}
    for entry in ticket["timeline"]:
        att_id = entry.get("photo_attachment_id")
        if att_id:
            att = conn.execute(
                "SELECT storage_rel_path FROM bill_attachments WHERE id = ? AND purged_at IS NULL;",
                (att_id,),
            ).fetchone()
            if att and att["storage_rel_path"]:
                photo_paths[att_id] = options.resolved_attachments_dir / str(
                    att["storage_rel_path"]
                )

    packet_data: dict[str, Any] = {
        "ticket": ticket,
        "house_name": str(hs["house_name"]) if hs else "ShareHouse",
        "property_address": hs["property_address"] if hs else None,
        "landlord_name": hs["landlord_name"] if hs else None,
        "landlord_email": hs["landlord_email"] if hs else None,
        "property_manager_agency": hs["property_manager_agency"] if hs else None,
        "photo_paths": {k: str(v) for k, v in photo_paths.items()},
        "generated_at": _utc_now_iso(),
    }

    if pdf_renderer is not None:
        return await pdf_renderer.render_maintenance_packet_pdf(packet_data)

    packet_data["photo_paths"] = photo_paths
    if semaphore is not None:
        async with semaphore:
            return await asyncio.to_thread(_render_maintenance_pdf_sync, packet_data)
    return await asyncio.to_thread(_render_maintenance_pdf_sync, packet_data)
