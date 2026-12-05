"""FastAPI dependency injection: identity, RBAC, DB connections, upload cap & idempotency."""

from __future__ import annotations

import hmac
import json
import re
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

from fastapi import Depends, Request, UploadFile

from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import DatabaseManager, begin_immediate
from sharehouse.schemas.common import RbacRole
from sharehouse.security.audit import AuditLogger
from sharehouse.security.auth_ingress import HaCoreAuthCache
from sharehouse.security.auth_portal import (
    SESSION_COOKIE_NAME,
    SESSION_IDLE_TTL,
    TokenBucketRateLimiter,
    sha256_hex,
    verify_origin_or_referer,
)
from sharehouse.security.rbac import (
    CallerIdentity,
    ensure_not_guest_expired,
    parse_utc_iso,
    require_roles,
)
from sharehouse.security.vault import SecretVault, VaultLockedError

STREAM_CHUNK_SIZE = 65536  # 64 KiB bounded chunk reads

_KIOSK_ALLOWED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GET", re.compile(r"^/api/v1/kiosk/summary$")),
    ("GET", re.compile(r"^/api/v1/announcements$")),
    ("GET", re.compile(r"^/api/v1/consumables$")),
    ("POST", re.compile(r"^/api/v1/consumables$")),
    ("POST", re.compile(r"^/api/v1/consumables/[^/]+/consume$")),
    ("POST", re.compile(r"^/api/v1/consumables/scan-barcode$")),
    ("POST", re.compile(r"^/api/v1/consumables/[^/]+/bought$")),
    ("POST", re.compile(r"^/api/v1/chores/occurrences/[^/]+/complete$")),
    ("GET", re.compile(r"^/api/v1/auth/me$")),
)
_MOBILE_PUSH_PATTERN = re.compile(r"^/api/v1/banking/mobile-push$")


class ApiError(Exception):
    """Structured HTTP API exception rendered as canonical ErrorResponse JSON."""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        message: str,
        details: dict[str, Any] | list[Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.details = details


def get_service_registry(request: Request) -> ServiceRegistry:
    return request.app.state.services  # type: ignore[no-any-return]


def get_runtime_options(request: Request) -> RuntimeOptions:
    return get_service_registry(request).options


def get_db_manager(request: Request) -> DatabaseManager:
    return get_service_registry(request).db


def get_db_conn(request: Request) -> Iterator[sqlite3.Connection]:
    db = get_db_manager(request)
    with db.raw_connection() as conn:
        yield conn


def get_vault(request: Request) -> SecretVault:
    return get_service_registry(request).vault


def get_audit_logger(request: Request) -> AuditLogger:
    return get_service_registry(request).audit


def get_auth_cache(request: Request) -> HaCoreAuthCache:
    return request.app.state.auth_cache  # type: ignore[no-any-return]


def get_rate_limiter(request: Request) -> TokenBucketRateLimiter:
    return request.app.state.rate_limiter  # type: ignore[no-any-return]


def _best_effort_audit_auth(
    request: Request,
    conn: sqlite3.Connection,
    *,
    action: str,
    entity_id: str,
    auth_channel: str,
    diff: dict[str, Any],
) -> None:
    try:
        audit = get_audit_logger(request)
        audit.log_event(
            conn,
            actor_ha_user_id=entity_id if auth_channel == "ingress" else None,
            actor_resident_id=None,
            actor_display_name="system",
            auth_channel=auth_channel,  # type: ignore[arg-type]
            action=action,
            entity_type="auth",
            entity_id=entity_id,
            diff=diff,
        )
    except VaultLockedError:
        pass
    except Exception:
        pass


def _is_kiosk_route_allowed(method: str, path: str) -> bool:
    m = method.upper()
    return any(allowed_m == m and pat.fullmatch(path) for allowed_m, pat in _KIOSK_ALLOWED_PATTERNS)


def _resolve_portal_bearer(
    request: Request,
    conn: sqlite3.Connection,
    token: str,
) -> CallerIdentity:
    vault = get_vault(request)
    path = request.url.path
    method = request.method.upper()

    # Check explicitly scoped portal_signing tokens (kiosk_ / mobile_push_) + DB kiosk_token invites
    matched_scope: str | None = None
    matched_resident_id: str | None = None

    try:
        for sid, label, expected in vault.list_entries_by_category("portal_signing"):
            label_lower = label.lower()
            if sid.startswith("mobile_push_") or label_lower.startswith("mobile_push:"):
                candidate_scope = "mobile_push"
            elif sid.startswith("kiosk_") or label_lower.startswith("kiosk:"):
                candidate_scope = "kiosk"
            else:
                continue
            if hmac.compare_digest(expected, token):
                matched_scope = candidate_scope
                break
    except VaultLockedError:
        pass

    if matched_scope is None:
        token_hash = sha256_hex(token)
        row = conn.execute(
            """
            SELECT ri.resident_id, ri.invite_type, ri.expires_at, ri.revoked_at,
                   r.display_name, r.role, r.is_active
            FROM resident_invites ri
            JOIN residents r ON r.id = ri.resident_id
            WHERE ri.token_sha256 = ? AND ri.invite_type = 'kiosk_token';
            """,
            (token_hash,),
        ).fetchone()
        if (
            row is not None
            and row["revoked_at"] is None
            and int(row["is_active"]) == 1
            and datetime.now(UTC) < parse_utc_iso(str(row["expires_at"]))
        ):
            matched_scope = "kiosk"
            matched_resident_id = str(row["resident_id"])

    if matched_scope is None:
        raise ApiError(401, "invalid_bearer_token", "Invalid or expired Bearer token")

    if matched_scope == "mobile_push":
        if not (method == "POST" and _MOBILE_PUSH_PATTERN.fullmatch(path)):
            raise ApiError(
                403,
                "token_scope_forbidden",
                "Mobile push token is scoped strictly to POST /api/v1/banking/mobile-push",
            )
        return CallerIdentity(
            resident_id="system_mobile_push",
            display_name="Mobile Push Collector",
            role="member",
            ha_user_id=None,
            auth_channel="external_portal",
            is_active=True,
            token_scope="mobile_push",
            listener="portal",
        )

    # Kiosk Bearer scope enforcement
    if not _is_kiosk_route_allowed(method, path):
        raise ApiError(
            403,
            "kiosk_scope_forbidden",
            f"Kiosk Bearer token is not permitted on {method} {path}",
        )
    return CallerIdentity(
        resident_id=matched_resident_id or "kiosk_device",
        display_name="Kitchen Kiosk",
        role="member",
        ha_user_id=None,
        auth_channel="external_portal",
        is_active=True,
        token_scope="kiosk",
        listener="portal",
    )


async def get_caller_identity(
    request: Request,
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> CallerIdentity:
    listener = getattr(request.state, "listener", "ingress")

    if listener == "core":
        return CallerIdentity(
            resident_id="core_integration",
            display_name="HA Core Integration",
            role="admin",
            ha_user_id=None,
            auth_channel="system_scheduler",
            is_active=True,
            token_scope="core_integration",
            listener="core",
        )

    if listener == "ingress":
        ha_user_id: str | None = getattr(request.state, "ha_user_id", None)
        if not ha_user_id:
            raise ApiError(401, "missing_user_id", "Missing X-Remote-User-Id header")

        row = conn.execute(
            """
            SELECT id, house_id, ha_user_id, display_name, role, is_active, expires_at
            FROM residents
            WHERE ha_user_id = ?;
            """,
            (ha_user_id,),
        ).fetchone()
        if row is None or int(row["is_active"]) == 0:
            cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM residents;").fetchone()
            needs_bootstrap = int(cnt_row["cnt"]) == 0 if cnt_row is not None else True
            _best_effort_audit_auth(
                request,
                conn,
                action="auth.unmapped_ha_user",
                entity_id=ha_user_id,
                auth_channel="ingress",
                diff={"needs_bootstrap": needs_bootstrap, "path": request.url.path},
            )
            raise ApiError(
                403,
                "resident_not_linked",
                "Home Assistant user is not linked to an active ShareHouse resident",
                details={"needs_bootstrap": needs_bootstrap},
            )

        # Check HA Core WS active status if cache is populated
        auth_cache = get_auth_cache(request)
        if auth_cache._users_by_id or auth_cache.supervisor_token:
            try:
                ha_user = await auth_cache.get_user(ha_user_id, refresh_on_miss=True)
                if ha_user is not None and not ha_user.is_active:
                    raise ApiError(
                        403,
                        "ha_user_inactive",
                        "Home Assistant user is inactive in Core auth",
                    )
            except ApiError:
                raise
            except Exception:
                pass

        identity = CallerIdentity(
            resident_id=str(row["id"]),
            display_name=str(row["display_name"]),
            role=row["role"],
            ha_user_id=ha_user_id,
            auth_channel="ingress",
            is_active=bool(int(row["is_active"])),
            expires_at=row["expires_at"],
            listener="ingress",
        )
        ensure_not_guest_expired(identity)
        return identity

    # Listener B (:8098 External Portal)
    auth_header = request.headers.get("authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if not token:
            raise ApiError(401, "invalid_bearer_token", "Empty Bearer token")
        return _resolve_portal_bearer(request, conn, token)

    raw_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_cookie:
        raise ApiError(401, "unauthenticated", "Missing external portal session cookie")

    sess_row = conn.execute(
        """
        SELECT es.id AS session_id, es.resident_id, es.csrf_token_sha256,
               es.idle_expires_at, es.absolute_expires_at, es.revoked_at,
               r.display_name, r.role, r.ha_user_id, r.is_active, r.expires_at
        FROM external_sessions es
        JOIN residents r ON r.id = es.resident_id
        WHERE es.session_token_sha256 = ?;
        """,
        (sha256_hex(raw_cookie),),
    ).fetchone()

    if sess_row is None or sess_row["revoked_at"] is not None:
        raise ApiError(401, "session_invalid", "Session is missing or revoked")

    now = datetime.now(UTC)
    if now >= parse_utc_iso(str(sess_row["idle_expires_at"])) or now >= parse_utc_iso(
        str(sess_row["absolute_expires_at"])
    ):
        raise ApiError(401, "session_expired", "External portal session expired")

    if int(sess_row["is_active"]) == 0:
        raise ApiError(403, "resident_inactive", "Resident account is inactive")

    if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        csrf_hdr = request.headers.get("x-csrf-token", "")
        if not csrf_hdr or not hmac.compare_digest(
            sha256_hex(csrf_hdr), str(sess_row["csrf_token_sha256"])
        ):
            raise ApiError(403, "csrf_invalid", "Missing or invalid X-CSRF-Token")
        if not verify_origin_or_referer(
            origin=request.headers.get("origin"),
            referer=request.headers.get("referer"),
            host=request.headers.get("host"),
        ):
            raise ApiError(403, "origin_mismatch", "Origin/Referer mismatch")

    # Slide idle window
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    new_idle = (now + SESSION_IDLE_TTL).strftime("%Y-%m-%dT%H:%M:%SZ")
    with begin_immediate(conn):
        conn.execute(
            "UPDATE external_sessions SET last_seen_at = ?, idle_expires_at = ? WHERE id = ?;",
            (now_iso, new_idle, str(sess_row["session_id"])),
        )

    identity = CallerIdentity(
        resident_id=str(sess_row["resident_id"]),
        display_name=str(sess_row["display_name"]),
        role=sess_row["role"],
        ha_user_id=sess_row["ha_user_id"],
        auth_channel="external_portal",
        is_active=True,
        expires_at=sess_row["expires_at"],
        session_id=str(sess_row["session_id"]),
        listener="portal",
    )
    ensure_not_guest_expired(identity, now_utc=now)
    return identity


def require_roles_dep(*roles: RbacRole) -> Callable[..., CallerIdentity]:
    allowed = frozenset(roles)

    def _guard(identity: CallerIdentity = Depends(get_caller_identity)) -> CallerIdentity:
        return require_roles(identity, allowed)

    return _guard


require_admin = require_roles_dep("admin")
require_member_or_admin = require_roles_dep("admin", "member")
require_any_resident = require_roles_dep("admin", "member", "guest", "former_tenant")


async def read_upload_bytes_capped(
    upload: UploadFile | Request,
    max_upload_mb: int,
) -> bytes:
    """Read an UploadFile or raw Request stream in 64 KiB chunks, aborting on excess (413)."""
    max_bytes = max_upload_mb * 1024 * 1024
    chunks: list[bytes] = []
    total = 0

    if isinstance(upload, Request):
        content_length = upload.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > max_bytes:
            raise ApiError(
                413,
                "payload_too_large",
                f"Upload exceeds configured limit of {max_upload_mb} MiB",
            )
        async for chunk in upload.stream():
            total += len(chunk)
            if total > max_bytes:
                raise ApiError(
                    413,
                    "payload_too_large",
                    f"Upload exceeds configured limit of {max_upload_mb} MiB",
                )
            chunks.append(chunk)
    else:
        while True:
            chunk = await upload.read(STREAM_CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ApiError(
                    413,
                    "payload_too_large",
                    f"Upload exceeds configured limit of {max_upload_mb} MiB",
                )
            chunks.append(chunk)

    return b"".join(chunks)


def _resident_exists(conn: sqlite3.Connection, resident_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM residents WHERE id = ?;", (resident_id,)).fetchone()
    return row is not None


def check_idempotency_key(
    conn: sqlite3.Connection,
    *,
    resident_id: str,
    endpoint: str,
    idempotency_key: str | None,
) -> tuple[int, str | None] | None:
    """Return cached (response_status, resource_id) if Idempotency-Key was already applied."""
    if not idempotency_key or not _resident_exists(conn, resident_id):
        return None
    row = conn.execute(
        """
        SELECT response_status, resource_id
        FROM client_idempotency_keys
        WHERE resident_id = ? AND endpoint = ? AND idempotency_key = ?;
        """,
        (resident_id, endpoint, idempotency_key),
    ).fetchone()
    if row is None:
        return None
    return (int(row["response_status"]), row["resource_id"])


def record_idempotency_key(
    conn: sqlite3.Connection,
    *,
    resident_id: str,
    endpoint: str,
    idempotency_key: str | None,
    response_status: int,
    resource_id: str | None,
) -> None:
    if not idempotency_key or not _resident_exists(conn, resident_id):
        return
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        """
        INSERT OR IGNORE INTO client_idempotency_keys (
            id, resident_id, endpoint, idempotency_key, response_status, resource_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?);
        """,
        (
            f"idem_{uuid.uuid4().hex}",
            resident_id,
            endpoint,
            idempotency_key,
            response_status,
            resource_id,
            now_iso,
        ),
    )


def json_error_body(
    error_code: str,
    message: str,
    details: dict[str, Any] | list[Any] | None = None,
) -> dict[str, Any]:
    return {
        "error_code": error_code,
        "message": message,
        "details": details,
        "request_id": str(uuid.uuid4()),
    }


def parse_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    val = json.loads(raw)
    return val if isinstance(val, list) else []
