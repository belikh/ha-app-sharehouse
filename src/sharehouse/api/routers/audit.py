"""Append-only HMAC-SHA256 Audit Log query & chain verification router."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    require_any_resident,
    require_member_or_admin,
)
from sharehouse.schemas.common import AuditEventListResponse, AuditVerifyResponse
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import CallerIdentity

router = APIRouter(tags=["Audit"])


@router.get("/api/v1/audit/events", response_model=AuditEventListResponse)
def list_audit_events(
    entity_type: str | None = Query(default=None),
    entity_id: str | None = Query(default=None),
    action: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> AuditEventListResponse:
    if identity.role == "guest":
        raise ApiError(403, "forbidden_role", "Guests cannot access household audit logs")
    return audit.list_events(
        conn,
        caller_role=identity.role,
        caller_resident_id=identity.resident_id,
        entity_type=entity_type,
        entity_id=entity_id,
        action=action,
        limit=limit,
        offset=offset,
    )


@router.get("/api/v1/audit/verify", response_model=AuditVerifyResponse)
def verify_audit_hash_chain(
    _identity: CallerIdentity = Depends(require_member_or_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> AuditVerifyResponse:
    return audit.verify_chain(conn)
