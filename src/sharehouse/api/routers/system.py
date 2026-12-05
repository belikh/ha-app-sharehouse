"""System health, runtime info, dynamic PWA manifest, and encrypted archive export/import."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import secrets
import sqlite3
from datetime import UTC, datetime
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse

from sharehouse import __version__
from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_db_conn,
    get_db_manager,
    get_runtime_options,
    get_service_registry,
    get_vault,
    read_upload_bytes_capped,
    require_admin,
    require_member_or_admin,
)
from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import SCHEMA_SQL_PATH, DatabaseManager, begin_immediate
from sharehouse.schemas.common import HealthResponse, SystemInfoResponse
from sharehouse.security.audit import (
    GENESIS_PREV_HASH,
    AuditLogger,
    compute_audit_event_hash,
)
from sharehouse.security.auth_ingress import escape_ingress_json, validate_ingress_path
from sharehouse.security.rbac import CallerIdentity
from sharehouse.security.vault import SecretVault, VaultLockedError

router = APIRouter(tags=["System"])

_ARCHIVE_TABLES: tuple[str, ...] = (
    "house_settings",
    "rooms",
    "residents",
    "resident_privacy_settings",
    "occupancies",
    "vendor_profiles",
    "bills",
    "bill_line_items",
    "bill_splits",
    "resident_cent_debts",
    "journal_entries",
    "ledger_lines",
    "audit_events",
)


def _extract_schema_triggers() -> list[str]:
    sql = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    triggers: list[str] = []
    cur: list[str] = []
    in_trg = False
    for line in sql.splitlines():
        if line.startswith("CREATE TRIGGER "):
            in_trg = True
            cur = [line]
        elif in_trg:
            cur.append(line)
            if line.strip() == "END;":
                triggers.append("\n".join(cur))
                in_trg = False
    return triggers


@router.get("/api/health", response_model=HealthResponse)
def get_watchdog_health(
    db: DatabaseManager = Depends(get_db_manager),
) -> HealthResponse | JSONResponse:
    if not db.ping():
        raise ApiError(503, "db_unavailable", "Database liveness check failed")
    return HealthResponse(status="ok")


@router.get("/api/v1/health", response_model=HealthResponse)
def get_health_v1(
    db: DatabaseManager = Depends(get_db_manager),
) -> HealthResponse:
    if not db.ping():
        raise ApiError(503, "db_unavailable", "Database liveness check failed")
    return HealthResponse(status="ok")


@router.get("/api/v1/system/info", response_model=SystemInfoResponse)
def get_system_info(
    _identity: CallerIdentity = Depends(require_member_or_admin),
    options: RuntimeOptions = Depends(get_runtime_options),
    vault: SecretVault = Depends(get_vault),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> SystemInfoResponse:
    mqtt_bridge = registry.extra.get("mqtt_bridge")
    mqtt_connected = bool(getattr(mqtt_bridge, "is_connected", False))
    return SystemInfoResponse(
        version=__version__,
        slug="sharehouse",
        default_currency=options.default_currency,
        timezone=options.timezone,
        backup_mode=options.backup_mode,
        raw_artifact_retention=options.raw_artifact_retention,
        mqtt_connected=mqtt_connected,
        vault_locked=vault.is_locked,
        external_portal_enabled=options.external_portal_enabled,
    )


@router.get("/manifest.webmanifest")
def get_dynamic_pwa_manifest(request: Request) -> Response:
    listener = getattr(request.state, "listener", "ingress")
    ingress_path = getattr(request.state, "ingress_path", None)
    if listener == "ingress":
        raw_hdr = request.headers.get("x-ingress-path")
        if raw_hdr is not None and ingress_path is None:
            try:
                ingress_path = validate_ingress_path(raw_hdr)
            except ValueError as exc:
                raise ApiError(400, "invalid_ingress_path", "Invalid X-Ingress-Path") from exc
        base_url = f"{ingress_path.rstrip('/')}/" if ingress_path else "./"
    else:
        base_url = "/"

    manifest_obj = {
        "name": "ShareHouse",
        "short_name": "ShareHouse",
        "start_url": base_url,
        "scope": base_url,
        "display": "standalone",
        "background_color": "#0f172a",
        "theme_color": "#0f172a",
    }
    body = escape_ingress_json(manifest_obj)
    return Response(
        content=body,
        media_type="application/manifest+json",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "private, no-store",
        },
    )


def _derive_archive_key(passphrase: str, salt: bytes) -> bytes:
    from argon2.low_level import Type as Argon2Type
    from argon2.low_level import hash_secret_raw

    return hash_secret_raw(
        secret=passphrase.encode("utf-8"),
        salt=salt,
        time_cost=3,
        memory_cost=65536,
        parallelism=1,
        hash_len=32,
        type=Argon2Type.ID,
    )


@router.get("/api/v1/system/export-archive")
def export_portable_archive(
    passphrase: str | None = Query(default=None, min_length=12),
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    vault: SecretVault = Depends(get_vault),
    audit: AuditLogger = Depends(get_audit_logger),
) -> Response:
    tables_dump: dict[str, list[dict[str, Any]]] = {}
    for table in _ARCHIVE_TABLES:
        rows = conn.execute(f"SELECT * FROM {table};").fetchall()
        tables_dump[table] = [dict(r) for r in rows]

    vault_manifest = [m.model_dump(mode="json") for m in vault.list_metadata()]
    payload_bytes = json.dumps(
        {
            "format": "sharehouse-portable-archive-v1",
            "exported_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "version": __version__,
            "tables": tables_dump,
            "vault_manifest": vault_manifest,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()

    salt: bytes | None = None
    if passphrase:
        salt = secrets.token_bytes(16)
        key = _derive_archive_key(passphrase, salt)
        key_mode = "passphrase"
    else:
        key = vault.get_or_create_system_secret(
            secret_id="sys_archive_export_key",
            category="portal_signing",
            label="Portable Archive Export Key",
            num_bytes=32,
        )
        key_mode = "vault_key"

    nonce = secrets.token_bytes(12)
    ciphertext = AESGCM(key).encrypt(nonce, payload_bytes, b"sharehouse:archive:v1")

    envelope = json.dumps(
        {
            "format": "sharehouse-encrypted-archive-v1",
            "key_mode": key_mode,
            "salt_hex": salt.hex() if salt else None,
            "nonce_hex": nonce.hex(),
            "payload_sha256": payload_sha256,
            "ciphertext_hex": ciphertext.hex(),
        },
        separators=(",", ":"),
    ).encode("utf-8")

    with contextlib.suppress(VaultLockedError):
        audit.log_event(
            conn,
            actor_ha_user_id=identity.ha_user_id,
            actor_resident_id=identity.resident_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            action="export.generated",
            entity_type="system",
            entity_id="portable_archive",
            diff={"payload_sha256": payload_sha256, "key_mode": key_mode},
        )

    return Response(
        content=envelope,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": 'attachment; filename="sharehouse-archive.sharc"',
            "Cache-Control": "private, no-store",
        },
    )


def _verify_archive_ledger(tables: dict[str, Any]) -> None:
    journal_entries = tables.get("journal_entries") or []
    ledger_lines = tables.get("ledger_lines") or []
    if not isinstance(journal_entries, list) or not isinstance(ledger_lines, list):
        raise ApiError(400, "invalid_archive", "Malformed ledger tables in archive")

    total_debits = sum(int(row.get("debit_cents", 0)) for row in ledger_lines)
    total_credits = sum(int(row.get("credit_cents", 0)) for row in ledger_lines)
    if total_debits != total_credits:
        raise ApiError(400, "archive_unbalanced_ledger", "Archive ledger debits != credits")

    by_entry: dict[str, list[dict[str, Any]]] = {}
    for line in ledger_lines:
        je_id = str(line.get("journal_entry_id") or "")
        by_entry.setdefault(je_id, []).append(line)

    for je in journal_entries:
        if int(je.get("is_posted", 0)) == 1:
            je_id = str(je.get("id") or "")
            lines = by_entry.get(je_id, [])
            if len(lines) < 2:
                raise ApiError(
                    400,
                    "archive_unbalanced_ledger",
                    f"Sealed journal_entry {je_id!r} has fewer than 2 lines",
                )
            d = sum(int(x.get("debit_cents", 0)) for x in lines)
            c = sum(int(x.get("credit_cents", 0)) for x in lines)
            if d != c:
                raise ApiError(
                    400,
                    "archive_unbalanced_ledger",
                    f"Sealed journal_entry {je_id!r} debits != credits",
                )


def _verify_archive_audit_chain(tables: dict[str, Any], vault: SecretVault) -> None:
    raw_events = tables.get("audit_events") or []
    if not isinstance(raw_events, list):
        raise ApiError(400, "invalid_archive", "Malformed audit_events table in archive")
    if not raw_events:
        return

    signing_key = vault.get_audit_signing_key()
    ordered = sorted(raw_events, key=lambda r: int(r["id"]))
    expected_prev = GENESIS_PREV_HASH
    for row in ordered:
        prev_hash = str(row.get("prev_hash") or "")
        if not hmac.compare_digest(prev_hash, expected_prev):
            raise ApiError(
                400,
                "archive_audit_chain_invalid",
                f"Archive audit prev_hash mismatch at id={row.get('id')}",
            )
        expected_hash = compute_audit_event_hash(
            signing_key,
            prev_hash=prev_hash,
            timestamp_utc=str(row["timestamp_utc"]),
            actor_ha_user_id=row.get("actor_ha_user_id"),
            actor_resident_id=row.get("actor_resident_id"),
            actor_display_name=str(row["actor_display_name"]),
            auth_channel=str(row["auth_channel"]),
            action=str(row["action"]),
            entity_type=str(row["entity_type"]),
            entity_id=str(row["entity_id"]),
            diff_json=str(row["diff_json"]),
        )
        if not hmac.compare_digest(str(row.get("event_hash") or ""), expected_hash):
            raise ApiError(
                400,
                "archive_audit_chain_invalid",
                f"Archive audit event_hash mismatch at id={row.get('id')}",
            )
        expected_prev = expected_hash


def _restore_archive_tables(conn: sqlite3.Connection, tables: dict[str, Any]) -> None:
    all_tables = [
        str(r["name"])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
        ).fetchall()
    ]
    preserved = {"accounts", "alembic_version"}
    trigger_names = [
        str(r["name"])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger';").fetchall()
    ]

    conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        with begin_immediate(conn):
            for trg in trigger_names:
                conn.execute(f'DROP TRIGGER IF EXISTS "{trg}";')

            for tbl in reversed(all_tables):
                if tbl not in preserved:
                    conn.execute(f'DELETE FROM "{tbl}";')

            for tbl in _ARCHIVE_TABLES:
                rows = tables.get(tbl) or []
                if not isinstance(rows, list) or not rows:
                    continue
                xinfo = conn.execute(f'PRAGMA table_xinfo("{tbl}");').fetchall()
                insertable_cols = [str(col["name"]) for col in xinfo if int(col["hidden"]) == 0]
                col_list = ", ".join(f'"{c}"' for c in insertable_cols)
                placeholders = ", ".join("?" for _ in insertable_cols)
                stmt = f'INSERT INTO "{tbl}" ({col_list}) VALUES ({placeholders});'
                for row in rows:
                    values = tuple(row.get(c) for c in insertable_cols)
                    conn.execute(stmt, values)

            for trg_sql in _extract_schema_triggers():
                conn.execute(trg_sql)

            fk_violations = conn.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise ApiError(
                    400,
                    "archive_foreign_key_violation",
                    f"Restored archive failed foreign_key_check: {len(fk_violations)} violations",
                )
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


@router.post("/api/v1/system/import-archive")
async def import_portable_archive(
    archive: UploadFile = File(...),
    passphrase: str | None = Form(default=None),
    dry_run: bool = Form(default=True),
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
    vault: SecretVault = Depends(get_vault),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, Any]:
    raw_bytes = await read_upload_bytes_capped(archive, options.max_upload_mb)
    try:
        envelope = json.loads(raw_bytes.decode("utf-8"))
        if (
            not isinstance(envelope, dict)
            or envelope.get("format") != "sharehouse-encrypted-archive-v1"
        ):
            raise ValueError("Invalid archive envelope format")
        nonce = bytes.fromhex(str(envelope["nonce_hex"]))
        ciphertext = bytes.fromhex(str(envelope["ciphertext_hex"]))
        expected_sha256 = str(envelope["payload_sha256"])
        key_mode = str(envelope["key_mode"])
    except Exception as exc:
        raise ApiError(400, "invalid_archive", f"Malformed archive payload: {exc}") from exc

    if key_mode == "passphrase":
        if not passphrase:
            raise ApiError(400, "passphrase_required", "Archive passphrase is required")
        salt_hex = envelope.get("salt_hex")
        if not isinstance(salt_hex, str):
            raise ApiError(400, "invalid_archive", "Missing KDF salt in archive")
        key = _derive_archive_key(passphrase, bytes.fromhex(salt_hex))
    else:
        key = vault.get_or_create_system_secret(
            secret_id="sys_archive_export_key",
            category="portal_signing",
            label="Portable Archive Export Key",
            num_bytes=32,
        )

    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, b"sharehouse:archive:v1")
    except InvalidTag as exc:
        raise ApiError(400, "archive_decrypt_failed", "Archive decryption failed") from exc

    actual_sha256 = hashlib.sha256(plaintext).hexdigest()
    if not hmac.compare_digest(actual_sha256, expected_sha256):
        raise ApiError(400, "archive_checksum_mismatch", "Archive SHA-256 checksum mismatch")

    data = json.loads(plaintext.decode("utf-8"))
    tables = data.get("tables")
    if not isinstance(tables, dict):
        raise ApiError(400, "invalid_archive", "Missing tables map in archive")

    _verify_archive_ledger(tables)
    _verify_archive_audit_chain(tables, vault)

    if not dry_run:
        _restore_archive_tables(conn, tables)
        with contextlib.suppress(VaultLockedError):
            audit.log_event(
                conn,
                actor_ha_user_id=identity.ha_user_id,
                actor_resident_id=identity.resident_id,
                actor_display_name=identity.display_name,
                auth_channel=identity.auth_channel,
                action="system.archive_imported",
                entity_type="system",
                entity_id="portable_archive",
                diff={"tables_checked": len(tables), "payload_sha256": actual_sha256},
            )

    return {
        "verified": True,
        "restored": not dry_run,
        "tables_checked": len(tables),
    }
