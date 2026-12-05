"""Encrypted Secret Vault REST router (admin-only, write-only masked responses)."""

from __future__ import annotations

import contextlib
import sqlite3

from fastapi import APIRouter, Depends, Request, Response

from sharehouse.api.deps import ApiError, get_audit_logger, get_db_conn, get_vault, require_admin
from sharehouse.schemas.common import (
    VaultSecretCreate,
    VaultSecretMetadata,
    VaultSecretRotate,
    VaultUnlockRequest,
)
from sharehouse.security.audit import AuditLogger
from sharehouse.security.rbac import CallerIdentity
from sharehouse.security.vault import SecretVault, VaultLockedError

router = APIRouter(tags=["Vault"])


def _audit_vault(
    audit: AuditLogger,
    conn: sqlite3.Connection,
    identity: CallerIdentity,
    *,
    action: str,
    secret_id: str,
    category: str,
) -> None:
    with contextlib.suppress(VaultLockedError):
        audit.log_event(
            conn,
            actor_ha_user_id=identity.ha_user_id,
            actor_resident_id=identity.resident_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            action=action,
            entity_type="vault_secret",
            entity_id=secret_id,
            diff={"category": category},
        )


@router.get("/api/v1/vault", response_model=list[VaultSecretMetadata])
def list_vault_secrets(
    _identity: CallerIdentity = Depends(require_admin),
    vault: SecretVault = Depends(get_vault),
) -> list[VaultSecretMetadata]:
    return vault.list_metadata()


@router.post("/api/v1/vault", response_model=VaultSecretMetadata, status_code=201)
def create_vault_secret(
    body: VaultSecretCreate,
    identity: CallerIdentity = Depends(require_admin),
    vault: SecretVault = Depends(get_vault),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> VaultSecretMetadata:
    meta = vault.create_secret(
        category=body.category,
        label=body.label,
        plaintext_value=body.plaintext_value,
        expires_at=body.expires_at,
    )
    _audit_vault(
        audit,
        conn,
        identity,
        action="vault.secret_created",
        secret_id=meta.id,
        category=meta.category,
    )
    return meta


@router.put("/api/v1/vault/{secret_id}", response_model=VaultSecretMetadata)
def rotate_vault_secret(
    secret_id: str,
    body: VaultSecretRotate,
    identity: CallerIdentity = Depends(require_admin),
    vault: SecretVault = Depends(get_vault),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> VaultSecretMetadata:
    meta = vault.rotate_secret(
        secret_id,
        plaintext_value=body.plaintext_value,
        expires_at=body.expires_at,
    )
    _audit_vault(
        audit,
        conn,
        identity,
        action="vault.secret_rotated",
        secret_id=meta.id,
        category=meta.category,
    )
    return meta


@router.delete("/api/v1/vault/{secret_id}", status_code=204)
def delete_vault_secret(
    secret_id: str,
    identity: CallerIdentity = Depends(require_admin),
    vault: SecretVault = Depends(get_vault),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> Response:
    vault.delete_secret(secret_id)
    _audit_vault(
        audit,
        conn,
        identity,
        action="vault.secret_deleted",
        secret_id=secret_id,
        category="unknown",
    )
    return Response(status_code=204)


@router.post("/api/v1/vault/unlock")
def unlock_vault(
    request: Request,
    body: VaultUnlockRequest,
    _identity: CallerIdentity = Depends(require_admin),
    vault: SecretVault = Depends(get_vault),
) -> dict[str, bool]:
    if getattr(request.state, "listener", "ingress") != "ingress":
        raise ApiError(
            403,
            "ingress_only",
            "Vault unlock is strictly restricted to HA Ingress (:8099)",
        )
    vault.unlock(body.passphrase)
    return {"unlocked": True}
