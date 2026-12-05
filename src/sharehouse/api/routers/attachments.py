"""Generic & bill attachment upload/download router (/api/v1/attachments*)."""

from __future__ import annotations

import contextlib
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile
from pydantic import BaseModel, Field

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    get_runtime_options,
    read_upload_bytes_capped,
    require_any_resident,
    require_member_or_admin,
)
from sharehouse.config import RuntimeOptions
from sharehouse.db.engine import begin_immediate
from sharehouse.ingestion.retention import compute_retention_expires_at
from sharehouse.ingestion.triage import (
    compute_bytes_sha256,
    detect_magic_mime,
    is_allowed_attachment_mime,
)
from sharehouse.schemas.common import UtcDateTimeStr
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import (
    CallerIdentity,
    date_range_overlaps_occupancy,
    get_former_tenant_occupancy_windows,
)
from sharehouse.security.vault import VaultLockedError

router = APIRouter(tags=["Assets"])

AttachmentPurpose = Literal[
    "asset_receipt",
    "asset_manual",
    "condition_photo",
    "inspection_photo",
    "payment_proof",
    "consumable_receipt",
    "maintenance_photo",
]


class AttachmentMetadata(BaseModel):
    id: str
    filename: str
    detected_mime_type: str
    byte_size: int = Field(ge=1)
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    created_at: UtcDateTimeStr


@router.post("/api/v1/attachments", response_model=AttachmentMetadata, status_code=201)
async def upload_attachment(
    file: UploadFile = File(...),
    purpose: AttachmentPurpose | None = Form(default=None),
    identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
    audit: AuditLogger = Depends(get_audit_logger),
) -> AttachmentMetadata:
    raw_bytes = await read_upload_bytes_capped(file, options.max_upload_mb)
    if not raw_bytes:
        raise ApiError(400, "empty_upload", "Uploaded attachment is empty")

    detected_mime = detect_magic_mime(raw_bytes)
    if not is_allowed_attachment_mime(detected_mime):
        raise ApiError(
            415,
            "unsupported_media_type",
            "Only PDF, PNG, JPEG, and WebP attachments are supported",
        )
    assert detected_mime is not None

    sha = compute_bytes_sha256(raw_bytes)
    existing = conn.execute(
        "SELECT * FROM bill_attachments WHERE content_sha256 = ? LIMIT 1;",
        (sha,),
    ).fetchone()
    if existing is not None:
        return AttachmentMetadata(
            id=str(existing["id"]),
            filename=str(existing["filename"]),
            detected_mime_type=str(existing["detected_mime_type"]),
            byte_size=int(existing["byte_size"]),
            content_sha256=str(existing["content_sha256"]),
            created_at=str(existing["created_at"]),
        )

    house_row = conn.execute(
        "SELECT raw_artifact_retention FROM house_settings WHERE house_id = 'default';"
    ).fetchone()
    retention = (
        str(house_row["raw_artifact_retention"])
        if house_row is not None
        else options.raw_artifact_retention
    )

    filename = Path(file.filename or "attachment.bin").name[:255]
    ext = Path(filename).suffix[:12] or ".bin"
    att_id = f"att_{uuid.uuid4().hex}"
    rel_path = f"{att_id}{ext}"
    att_dir = options.resolved_attachments_dir
    att_dir.mkdir(parents=True, exist_ok=True)
    (att_dir / rel_path).resolve().write_bytes(raw_bytes)

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    exp_at = compute_retention_expires_at(retention)

    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO bill_attachments (
                id, ingested_email_id, uploaded_by_resident_id, filename,
                detected_mime_type, byte_size, content_sha256, storage_rel_path,
                is_encrypted_pdf, unlock_status, retention_expires_at, purged_at, created_at
            ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, 0, 'NOT_ENCRYPTED', ?, NULL, ?);
            """,
            (
                att_id,
                identity.resident_id,
                filename,
                detected_mime,
                len(raw_bytes),
                sha,
                rel_path,
                exp_at,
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
                action="attachment.uploaded",
                entity_type="bill_attachment",
                entity_id=att_id,
                diff={"purpose": purpose, "mime": detected_mime, "byte_size": len(raw_bytes)},
                in_existing_transaction=True,
            )

    return AttachmentMetadata(
        id=att_id,
        filename=filename,
        detected_mime_type=detected_mime,
        byte_size=len(raw_bytes),
        content_sha256=sha,
        created_at=now_iso,
    )


def _is_former_tenant_authorized_for_attachment(
    conn: sqlite3.Connection,
    *,
    attachment_id: str,
    resident_id: str,
    uploaded_by_resident_id: str | None,
) -> bool:
    if uploaded_by_resident_id == resident_id:
        return True

    # Own payment claim proof
    claim_row = conn.execute(
        """
        SELECT 1 FROM payment_claims
        WHERE proof_attachment_id = ?
          AND (resident_id = ? OR created_by_resident_id = ?)
        LIMIT 1;
        """,
        (attachment_id, resident_id, resident_id),
    ).fetchone()
    if claim_row is not None:
        return True

    # Bill attachment overlapping former_tenant occupancy window
    windows = get_former_tenant_occupancy_windows(conn, resident_id)
    if not windows:
        return False

    bill_rows = conn.execute(
        """
        SELECT issue_date, period_start, period_end
        FROM bills
        WHERE primary_attachment_id = ?;
        """,
        (attachment_id,),
    ).fetchall()
    for br in bill_rows:
        if date_range_overlaps_occupancy(
            windows,
            br["period_start"],
            br["period_end"],
            fallback_date=str(br["issue_date"]),
        ):
            return True

    return False


@router.get("/api/v1/attachments/{attachment_id}")
def download_attachment(
    attachment_id: str,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
    audit: AuditLogger = Depends(get_audit_logger),
) -> Response:
    row = conn.execute("SELECT * FROM bill_attachments WHERE id = ?;", (attachment_id,)).fetchone()
    if row is None:
        raise ApiError(404, "attachment_not_found", f"Attachment {attachment_id!r} not found")

    if identity.role == "guest":
        raise ApiError(
            403,
            "forbidden_role",
            "Guests are not permitted to download household attachments",
        )

    if identity.role == "former_tenant" and not _is_former_tenant_authorized_for_attachment(
        conn,
        attachment_id=attachment_id,
        resident_id=identity.resident_id,
        uploaded_by_resident_id=row["uploaded_by_resident_id"],
    ):
        raise ApiError(
            403,
            "attachment_out_of_scope",
            "Former tenant may only access attachments overlapping their occupancy window",
        )

    if row["purged_at"] is not None or not row["storage_rel_path"]:
        raise ApiError(
            410,
            "attachment_purged",
            "Attachment has been purged per raw_artifact_retention TTL",
        )

    root = options.resolved_attachments_dir.resolve()
    target = (root / str(row["storage_rel_path"])).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise ApiError(
            410,
            "attachment_purged",
            "Attachment file is no longer present on disk",
        )

    content = target.read_bytes()
    with contextlib.suppress(VaultLockedError):
        audit.log_event(
            conn,
            actor_ha_user_id=identity.ha_user_id,
            actor_resident_id=identity.resident_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            action="attachment.viewed",
            entity_type="bill_attachment",
            entity_id=attachment_id,
            diff={"filename": str(row["filename"])},
        )

    return Response(
        content=content,
        media_type=str(row["detected_mime_type"]),
        headers={
            "Content-Disposition": f'inline; filename="{Path(str(row["filename"])).name}"',
            "Cache-Control": "private, no-store",
        },
    )
