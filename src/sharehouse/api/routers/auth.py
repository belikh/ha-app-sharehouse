"""Authentication, first-boot bootstrap, invites, :8098 portal login & pending actions."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import secrets
import smtplib
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import webauthn
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import PublicKeyCredentialDescriptor

from sharehouse.api.deps import (
    ApiError,
    get_audit_logger,
    get_auth_cache,
    get_caller_identity,
    get_db_conn,
    get_rate_limiter,
    get_runtime_options,
    get_service_registry,
    get_vault,
    require_admin,
    require_any_resident,
)
from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.schemas.common import (
    AuthMeResponse,
    BootstrapRequest,
    ClaimInviteRequest,
    CreateInviteRequest,
    InviteResponse,
    MagicLinkRequest,
    MagicLinkVerifyRequest,
    PasskeyOptionsRequest,
    PasskeyOptionsResponse,
    PendingActionItem,
    PendingActionOption,
    PortalLoginRequest,
    ResolvePendingActionRequest,
)
from sharehouse.security.audit import AuditLogger
from sharehouse.security.auth_ingress import HaCoreAuthCache
from sharehouse.security.auth_portal import (
    SESSION_COOKIE_NAME,
    TokenBucketRateLimiter,
    create_portal_session,
    hash_password,
    revoke_resident_sessions,
    sha256_hex,
    verify_ha_auth_api,
    verify_password,
)
from sharehouse.security.rbac import CallerIdentity, parse_utc_iso
from sharehouse.security.vault import SecretVault, VaultLockedError

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Auth"])


class WebAuthnChallengeStore:
    """Bounded, single-use TTL store for WebAuthn registration & authentication challenges."""

    def __init__(self, ttl_seconds: float = 300.0, max_entries: int = 1000) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[bytes, str, str, float]] = OrderedDict()

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (_, _, _, exp) in self._entries.items() if now >= exp]
        for k in expired:
            self._entries.pop(k, None)
        while len(self._entries) >= self.max_entries:
            self._entries.popitem(last=False)

    def issue(self, challenge: bytes, *, flow: str, rp_id: str) -> str:
        challenge_b64 = bytes_to_base64url(challenge)
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            self._entries[challenge_b64] = (challenge, flow, rp_id, now + self.ttl_seconds)
        return challenge_b64

    def consume(self, challenge_b64: str, *, expected_flow: str) -> tuple[bytes, str] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.pop(challenge_b64, None)
            if entry is None:
                return None
            challenge_bytes, flow, rp_id, exp = entry
            if now >= exp or flow != expected_flow:
                return None
            return (challenge_bytes, rp_id)


def _get_challenge_store(registry: ServiceRegistry) -> WebAuthnChallengeStore:
    store = registry.extra.get("webauthn_challenges")
    if not isinstance(store, WebAuthnChallengeStore):
        store = WebAuthnChallengeStore()
        registry.extra["webauthn_challenges"] = store
    return store


def _expected_origins(request: Request, rp_id: str) -> list[str]:
    host_hdr = (request.headers.get("host") or request.url.netloc or rp_id).strip()
    scheme = request.url.scheme or "https"
    return list(
        dict.fromkeys(
            [
                f"{scheme}://{host_hdr}",
                f"https://{host_hdr}",
                f"https://{rp_id}",
                f"http://{host_hdr}",
                f"http://{rp_id}",
            ]
        )
    )


def _extract_client_data_challenge(credential: dict[str, Any]) -> str:
    resp = credential.get("response")
    if not isinstance(resp, dict):
        raise ValueError("Missing WebAuthn response object")
    client_data_b64 = resp.get("clientDataJSON")
    if not isinstance(client_data_b64, str) or not client_data_b64:
        raise ValueError("Missing WebAuthn clientDataJSON")
    raw_json = base64url_to_bytes(client_data_b64)
    parsed = json.loads(raw_json.decode("utf-8"))
    challenge = parsed.get("challenge")
    if not isinstance(challenge, str) or not challenge:
        raise ValueError("Missing challenge in clientDataJSON")
    return challenge


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pending_count(conn: sqlite3.Connection, resident_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM pending_action_queue WHERE resident_id = ? AND status = 'PENDING';",
        (resident_id,),
    ).fetchone()
    return int(row["cnt"]) if row is not None else 0


def _set_session_cookie(response: Response, raw_session: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_session,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
        max_age=30 * 24 * 3600,
    )


def _best_effort_audit(
    audit: AuditLogger,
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
    in_existing_transaction: bool = False,
) -> None:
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
            in_existing_transaction=in_existing_transaction,
        )


def _send_smtp_magic_link(smtp_cfg: dict[str, Any], to_email: str, raw_token: str) -> None:
    host = str(smtp_cfg["smtp_host"])
    port = int(smtp_cfg.get("smtp_port", 465))
    use_tls = bool(smtp_cfg.get("smtp_use_tls", port == 465))
    from_email = str(
        smtp_cfg.get("from_email") or smtp_cfg.get("username") or "noreply@sharehouse.local"
    )
    username = smtp_cfg.get("username")
    password = smtp_cfg.get("password")

    msg = EmailMessage()
    msg["Subject"] = "Your ShareHouse sign-in link"
    msg["From"] = from_email
    msg["To"] = to_email
    msg.set_content(
        "Use this single-use link within 15 minutes to sign in to ShareHouse:\n\n"
        f"/magic-link?token={raw_token}\n"
    )

    if use_tls:
        with smtplib.SMTP_SSL(host, port, timeout=10) as client:
            if username and password:
                client.login(str(username), str(password))
            client.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=10) as client:
            if smtp_cfg.get("smtp_starttls", True):
                client.starttls()
            if username and password:
                client.login(str(username), str(password))
            client.send_message(msg)


async def _dispatch_magic_link(
    registry: ServiceRegistry,
    vault: SecretVault,
    *,
    to_email: str,
    raw_token: str,
    resident_id: str,
) -> bool:
    hook = registry.extra.get("magic_link_sender")
    if callable(hook):
        res = hook(to_email=to_email, token=raw_token, resident_id=resident_id)
        if inspect.isawaitable(res):
            await res
        return True

    try:
        entries = vault.list_entries_by_category("email_imap")
    except VaultLockedError:
        return False

    for _sid, _label, plaintext in entries:
        try:
            cfg = json.loads(plaintext)
        except ValueError:
            continue
        if isinstance(cfg, dict) and cfg.get("smtp_host"):
            await asyncio.to_thread(_send_smtp_magic_link, cfg, to_email, raw_token)
            return True
    return False


@router.get("/api/v1/auth/me", response_model=AuthMeResponse)
def get_auth_me(
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> AuthMeResponse:
    return AuthMeResponse(
        resident_id=identity.resident_id,
        display_name=identity.display_name,
        role=identity.role,
        ha_user_id=identity.ha_user_id,
        auth_channel=identity.auth_channel,
        expires_at=identity.expires_at,
        is_active=identity.is_active,
        pending_confirmations_count=_pending_count(conn, identity.resident_id),
        csrf_token=identity.csrf_token,
    )


@router.get("/api/v1/actions/pending", response_model=list[PendingActionItem])
def list_pending_actions(
    status: str = Query(default="PENDING", pattern="^(PENDING|RESOLVED|EXPIRED|DISMISSED)$"),
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> list[PendingActionItem]:
    rows = conn.execute(
        """
        SELECT id, resident_id, domain, entity_id, entity_version, notification_tag,
               title, message, actions_json, status, resolved_action_id, resolved_at, created_at
        FROM pending_action_queue
        WHERE resident_id = ? AND status = ?
        ORDER BY created_at DESC;
        """,
        (identity.resident_id, status),
    ).fetchall()
    result: list[PendingActionItem] = []
    for r in rows:
        raw_actions = json.loads(str(r["actions_json"]))
        opts = [PendingActionOption(action=a["action"], title=a["title"]) for a in raw_actions]
        result.append(
            PendingActionItem(
                id=str(r["id"]),
                resident_id=str(r["resident_id"]),
                domain=r["domain"],
                entity_id=str(r["entity_id"]),
                entity_version=int(r["entity_version"]),
                notification_tag=str(r["notification_tag"]),
                title=str(r["title"]),
                message=str(r["message"]),
                actions=opts,
                status=r["status"],
                resolved_action_id=r["resolved_action_id"],
                resolved_at=r["resolved_at"],
                created_at=str(r["created_at"]),
            )
        )
    return result


@router.post("/api/v1/actions/{action_id}/resolve", response_model=PendingActionItem)
def resolve_pending_action(
    action_id: str,
    body: ResolvePendingActionRequest,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> PendingActionItem:
    with begin_immediate(conn):
        row = conn.execute(
            """
            SELECT id, resident_id, domain, entity_id, entity_version, notification_tag,
                   title, message, actions_json, status, resolved_action_id, resolved_at, created_at
            FROM pending_action_queue
            WHERE id = ?;
            """,
            (action_id,),
        ).fetchone()
        if row is None:
            raise ApiError(404, "action_not_found", f"Pending action {action_id!r} not found")
        if str(row["resident_id"]) != identity.resident_id and identity.role != "admin":
            raise ApiError(403, "forbidden", "Cannot resolve another resident's pending action")

        current_status = str(row["status"])
        now_iso = _utc_now_iso()
        if current_status == "PENDING":
            new_status = "RESOLVED" if body.resolution == "confirm" else "DISMISSED"
            resolved_act = body.selected_action_id or body.resolution
            conn.execute(
                """
                UPDATE pending_action_queue
                   SET status = ?, resolved_action_id = ?, resolved_at = ?, updated_at = ?
                 WHERE id = ?;
                """,
                (new_status, resolved_act, now_iso, now_iso, action_id),
            )
            current_status = new_status
            resolved_action_id: str | None = resolved_act
            resolved_at: str | None = now_iso
        else:
            resolved_action_id = row["resolved_action_id"]
            resolved_at = row["resolved_at"]

    raw_actions = json.loads(str(row["actions_json"]))
    return PendingActionItem(
        id=str(row["id"]),
        resident_id=str(row["resident_id"]),
        domain=row["domain"],
        entity_id=str(row["entity_id"]),
        entity_version=int(row["entity_version"]),
        notification_tag=str(row["notification_tag"]),
        title=str(row["title"]),
        message=str(row["message"]),
        actions=[PendingActionOption(action=a["action"], title=a["title"]) for a in raw_actions],
        status=current_status,
        resolved_action_id=resolved_action_id,
        resolved_at=resolved_at,
        created_at=str(row["created_at"]),
    )


@router.post("/api/v1/auth/bootstrap", response_model=AuthMeResponse, status_code=201)
async def bootstrap_house(
    request: Request,
    body: BootstrapRequest,
    conn: sqlite3.Connection = Depends(get_db_conn),
    auth_cache: HaCoreAuthCache = Depends(get_auth_cache),
    audit: AuditLogger = Depends(get_audit_logger),
) -> AuthMeResponse:
    if getattr(request.state, "listener", "ingress") != "ingress":
        raise ApiError(403, "ingress_only", "Bootstrap is only available on HA Ingress (:8099)")

    ha_user_id: str | None = getattr(request.state, "ha_user_id", None)
    if not ha_user_id:
        raise ApiError(401, "missing_user_id", "Missing X-Remote-User-Id header")

    try:
        ZoneInfo(body.timezone)
    except ZoneInfoNotFoundError as exc:
        raise ApiError(400, "invalid_timezone", f"Invalid timezone: {body.timezone!r}") from exc

    ha_user = await auth_cache.get_user(ha_user_id, refresh_on_miss=True)
    if ha_user is None or not ha_user.is_active or not (ha_user.is_owner or ha_user.is_admin):
        raise ApiError(
            403,
            "bootstrap_requires_ha_admin",
            "Only an active HA owner or admin from config/auth/list may bootstrap ShareHouse",
        )

    display_name = (
        getattr(request.state, "ha_display_name", None) or ha_user.name or "Head Tenant"
    )[:120]
    resident_id = f"res_{uuid.uuid4().hex[:16]}"
    now_iso = _utc_now_iso()

    with begin_immediate(conn):
        cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM residents;").fetchone()
        if cnt_row is not None and int(cnt_row["cnt"]) > 0:
            raise ApiError(409, "already_bootstrapped", "Household has already been bootstrapped")

        conn.execute(
            """
            INSERT OR REPLACE INTO house_settings (
                house_id, house_name, default_currency, timezone, vacancy_policy,
                created_at, updated_at
            ) VALUES ('default', ?, ?, ?, ?, ?, ?);
            """,
            (
                body.house_name,
                body.default_currency,
                body.timezone,
                body.vacancy_policy,
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name, role, is_active,
                ha_is_owner_cached, ha_is_admin_cached, created_at, updated_at
            ) VALUES (?, 'default', ?, ?, ?, 'admin', 1, ?, ?, ?, ?);
            """,
            (
                resident_id,
                ha_user_id,
                display_name,
                ha_user.name or display_name,
                1 if ha_user.is_owner else 0,
                1 if ha_user.is_admin else 0,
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
            (resident_id, resident_id, now_iso),
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=ha_user_id,
            actor_resident_id=resident_id,
            actor_display_name=display_name,
            auth_channel="ingress",
            action="resident.onboarded",
            entity_type="resident",
            entity_id=resident_id,
            diff={"bootstrap": True, "house_name": body.house_name, "role": "admin"},
            in_existing_transaction=True,
        )

    return AuthMeResponse(
        resident_id=resident_id,
        display_name=display_name,
        role="admin",
        ha_user_id=ha_user_id,
        auth_channel="ingress",
        expires_at=None,
        is_active=True,
        pending_confirmations_count=0,
        csrf_token=None,
    )


@router.post("/api/v1/auth/invites", response_model=InviteResponse, status_code=201)
def create_resident_invite(
    body: CreateInviteRequest,
    identity: CallerIdentity = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> InviteResponse:
    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    expires_iso = (now + timedelta(hours=body.ttl_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    invite_id = f"inv_{uuid.uuid4().hex[:16]}"
    raw_token = secrets.token_urlsafe(32)
    token_hash = sha256_hex(raw_token)

    with begin_immediate(conn):
        res_row = conn.execute(
            "SELECT id, role FROM residents WHERE id = ?;",
            (body.resident_id,),
        ).fetchone()
        if res_row is None:
            raise ApiError(404, "resident_not_found", f"Resident {body.resident_id!r} not found")

        if body.role == "guest":
            guest_exp = body.guest_expires_at or (now + timedelta(days=14)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            conn.execute(
                "UPDATE residents SET role = 'guest', expires_at = ?, updated_at = ? WHERE id = ?;",
                (guest_exp, now_iso, body.resident_id),
            )

        conn.execute(
            """
            INSERT INTO resident_invites (
                id, resident_id, token_sha256, invite_type, assigned_role,
                created_by_resident_id, expires_at, used_at, revoked_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?);
            """,
            (
                invite_id,
                body.resident_id,
                token_hash,
                body.invite_type,
                body.role,
                identity.resident_id,
                expires_iso,
                now_iso,
            ),
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=identity.ha_user_id,
            actor_resident_id=identity.resident_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            action="auth.invite_created",
            entity_type="resident_invite",
            entity_id=invite_id,
            diff={"resident_id": body.resident_id, "role": body.role, "type": body.invite_type},
            in_existing_transaction=True,
        )

    return InviteResponse(
        invite_id=invite_id,
        resident_id=body.resident_id,
        role=body.role,
        token=raw_token,
        claim_url=f"/invite?token={raw_token}",
        expires_at=expires_iso,
    )


@router.post("/api/v1/auth/invites/claim", response_model=AuthMeResponse)
def claim_resident_invite(
    request: Request,
    body: ClaimInviteRequest,
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
    auth_cache: HaCoreAuthCache = Depends(get_auth_cache),
    audit: AuditLogger = Depends(get_audit_logger),
    limiter: TokenBucketRateLimiter = Depends(get_rate_limiter),
) -> Response:
    client_ip = request.client.host if request.client else "unknown"
    rate_key = f"invite:{client_ip}"
    if limiter.is_limited(rate_key):
        raise ApiError(429, "rate_limited", "Too many failed invite attempts")

    listener = getattr(request.state, "listener", "ingress")
    if listener != "ingress" and body.password is None and body.webauthn_attestation is None:
        raise ApiError(
            400,
            "credential_required",
            "Either password or webauthn_attestation is required on the external portal",
        )

    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    token_hash = sha256_hex(body.token)

    with begin_immediate(conn):
        inv = conn.execute(
            """
            SELECT ri.id, ri.resident_id, ri.invite_type, ri.assigned_role,
                   ri.expires_at, ri.used_at, ri.revoked_at,
                   r.display_name, r.role, r.ha_user_id, r.is_active, r.expires_at AS guest_expires_at
            FROM resident_invites ri
            JOIN residents r ON r.id = ri.resident_id
            WHERE ri.token_sha256 = ?;
            """,
            (token_hash,),
        ).fetchone()
        if inv is None:
            limiter.record_failure(rate_key)
            raise ApiError(404, "invite_not_found", "Invite token not found")

        if (
            inv["used_at"] is not None
            or inv["revoked_at"] is not None
            or now >= parse_utc_iso(str(inv["expires_at"]))
        ):
            raise ApiError(410, "invite_expired", "Invite has expired or already been consumed")

        resident_id = str(inv["resident_id"])
        assigned_role = inv["assigned_role"]

        if listener == "ingress":
            ha_user_id = getattr(request.state, "ha_user_id", None)
            if not ha_user_id:
                raise ApiError(401, "missing_user_id", "Missing X-Remote-User-Id header")
            conn.execute(
                """
                UPDATE residents
                   SET ha_user_id = ?, role = ?, is_active = 1, updated_at = ?
                 WHERE id = ?;
                """,
                (ha_user_id, assigned_role, now_iso, resident_id),
            )
            conn.execute(
                "UPDATE resident_invites SET used_at = ? WHERE id = ?;",
                (now_iso, str(inv["id"])),
            )
            auth_cache.invalidate(ha_user_id)
            _best_effort_audit(
                audit,
                conn,
                actor_ha_user_id=ha_user_id,
                actor_resident_id=resident_id,
                actor_display_name=str(inv["display_name"]),
                auth_channel="ingress",
                action="resident.onboarded",
                entity_type="resident",
                entity_id=resident_id,
                diff={"invite_id": str(inv["id"]), "channel": "ingress"},
                in_existing_transaction=True,
            )
            me = AuthMeResponse(
                resident_id=resident_id,
                display_name=str(inv["display_name"]),
                role=assigned_role,
                ha_user_id=ha_user_id,
                auth_channel="ingress",
                expires_at=inv["guest_expires_at"],
                is_active=True,
                pending_confirmations_count=_pending_count(conn, resident_id),
                csrf_token=None,
            )
            return JSONResponse(status_code=200, content=me.model_dump(mode="json"))

        # External Portal (:8098) invite claim
        if body.webauthn_attestation is not None:
            challenge_store = _get_challenge_store(registry)
            try:
                challenge_b64 = _extract_client_data_challenge(body.webauthn_attestation)
                consumed = challenge_store.consume(challenge_b64, expected_flow="register")
                if consumed is None:
                    raise ValueError("Missing, expired, or already used registration challenge")
                challenge_bytes, rp_id = consumed
                verified = webauthn.verify_registration_response(
                    credential=body.webauthn_attestation,
                    expected_challenge=challenge_bytes,
                    expected_rp_id=rp_id,
                    expected_origin=_expected_origins(request, rp_id),
                )
            except Exception as exc:
                raise ApiError(
                    400,
                    "invalid_webauthn_attestation",
                    f"WebAuthn registration verification failed: {exc}",
                ) from exc

            cred_id_b64 = bytes_to_base64url(verified.credential_id)
            transports_raw = (body.webauthn_attestation.get("response") or {}).get("transports")
            transports_json = json.dumps(transports_raw if isinstance(transports_raw, list) else [])
            conn.execute(
                """
                INSERT INTO webauthn_credentials (
                    id, resident_id, credential_id_b64url, public_key_cose,
                    sign_count, transports_json, device_label, last_used_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?);
                """,
                (
                    f"wcred_{uuid.uuid4().hex[:16]}",
                    resident_id,
                    cred_id_b64,
                    verified.credential_public_key,
                    int(verified.sign_count),
                    transports_json,
                    str(body.webauthn_attestation.get("device_label") or "Passkey"),
                    now_iso,
                ),
            )

        pw_hash = hash_password(body.password) if body.password else None
        if pw_hash is not None:
            conn.execute(
                """
                UPDATE residents
                   SET password_hash = ?, role = ?, is_active = 1, updated_at = ?
                 WHERE id = ?;
                """,
                (pw_hash, assigned_role, now_iso, resident_id),
            )
        else:
            conn.execute(
                "UPDATE residents SET role = ?, is_active = 1, updated_at = ? WHERE id = ?;",
                (assigned_role, now_iso, resident_id),
            )

        conn.execute(
            "UPDATE resident_invites SET used_at = ? WHERE id = ?;",
            (now_iso, str(inv["id"])),
        )
        auth_method = "passkey" if body.webauthn_attestation is not None else "argon2id_password"
        _sid, raw_session, raw_csrf = create_portal_session(
            conn,
            resident_id=resident_id,
            auth_method=auth_method,
            user_agent=request.headers.get("user-agent"),
            client_ip=client_ip,
            now_utc=now,
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=inv["ha_user_id"],
            actor_resident_id=resident_id,
            actor_display_name=str(inv["display_name"]),
            auth_channel="external_portal",
            action="resident.onboarded",
            entity_type="resident",
            entity_id=resident_id,
            diff={"invite_id": str(inv["id"]), "channel": "external_portal"},
            in_existing_transaction=True,
        )

    me = AuthMeResponse(
        resident_id=resident_id,
        display_name=str(inv["display_name"]),
        role=assigned_role,
        ha_user_id=inv["ha_user_id"],
        auth_channel="external_portal",
        expires_at=inv["guest_expires_at"],
        is_active=True,
        pending_confirmations_count=_pending_count(conn, resident_id),
        csrf_token=raw_csrf,
    )
    resp = JSONResponse(status_code=200, content=me.model_dump(mode="json"))
    _set_session_cookie(resp, raw_session)
    return resp


@router.post("/api/v1/auth/login", response_model=AuthMeResponse)
async def portal_login(
    request: Request,
    body: PortalLoginRequest,
    conn: sqlite3.Connection = Depends(get_db_conn),
    options: RuntimeOptions = Depends(get_runtime_options),
    registry: ServiceRegistry = Depends(get_service_registry),
    auth_cache: HaCoreAuthCache = Depends(get_auth_cache),
    audit: AuditLogger = Depends(get_audit_logger),
    limiter: TokenBucketRateLimiter = Depends(get_rate_limiter),
) -> Response:
    client_ip = request.client.host if request.client else "unknown"
    ident = (body.email or body.username or "anonymous").strip().lower()
    ip_key = f"login_ip:{client_ip}"
    id_key = f"login_id:{ident}"
    if limiter.is_limited(ip_key) or limiter.is_limited(id_key):
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=None,
            actor_resident_id=None,
            actor_display_name="unknown",
            auth_channel="external_portal",
            action="auth.external_login_failed",
            entity_type="auth",
            entity_id=ident,
            diff={"reason": "rate_limited", "client_ip": client_ip},
        )
        raise ApiError(429, "rate_limited", "Too many failed login attempts")

    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    resident_row: sqlite3.Row | None = None
    session_auth_method = "argon2id_password"

    if body.auth_method == "password":
        if not body.email or not body.password:
            raise ApiError(400, "missing_credentials", "email and password are required")
        resident_row = conn.execute(
            """
            SELECT id, display_name, role, ha_user_id, is_active, expires_at, password_hash
            FROM residents
            WHERE lower(email) = lower(?);
            """,
            (body.email.strip(),),
        ).fetchone()
        if (
            resident_row is None
            or not resident_row["password_hash"]
            or not verify_password(body.password, str(resident_row["password_hash"]))
        ):
            limiter.record_failure(ip_key)
            limiter.record_failure(id_key)
            _best_effort_audit(
                audit,
                conn,
                actor_ha_user_id=None,
                actor_resident_id=str(resident_row["id"]) if resident_row else None,
                actor_display_name=ident,
                auth_channel="external_portal",
                action="auth.external_login_failed",
                entity_type="auth",
                entity_id=ident,
                diff={"auth_method": "password", "client_ip": client_ip},
            )
            raise ApiError(401, "invalid_credentials", "Invalid email or password")
        session_auth_method = "argon2id_password"

    elif body.auth_method == "ha_auth_api":
        if not body.username or not body.password:
            raise ApiError(400, "missing_credentials", "username and password are required")
        ha_user = await verify_ha_auth_api(
            username=body.username,
            password=body.password,
            options=options,
            auth_cache=auth_cache,
        )
        if ha_user is None:
            limiter.record_failure(ip_key)
            limiter.record_failure(id_key)
            _best_effort_audit(
                audit,
                conn,
                actor_ha_user_id=None,
                actor_resident_id=None,
                actor_display_name=ident,
                auth_channel="external_portal",
                action="auth.external_login_failed",
                entity_type="auth",
                entity_id=ident,
                diff={"auth_method": "ha_auth_api", "client_ip": client_ip},
            )
            raise ApiError(401, "invalid_ha_credentials", "Invalid or inactive HA credentials")

        resident_row = conn.execute(
            """
            SELECT id, display_name, role, ha_user_id, is_active, expires_at
            FROM residents
            WHERE ha_user_id = ?;
            """,
            (ha_user.id,),
        ).fetchone()
        if resident_row is None or int(resident_row["is_active"]) == 0:
            raise ApiError(
                403,
                "resident_not_linked",
                "HA user is not linked to an active ShareHouse resident",
            )
        session_auth_method = "ha_auth_api"

    else:
        assertion = body.webauthn_assertion
        if not isinstance(assertion, dict):
            limiter.record_failure(ip_key)
            raise ApiError(401, "invalid_passkey", "Missing passkey assertion")
        cred_id = str(assertion.get("id") or "")
        if not cred_id:
            limiter.record_failure(ip_key)
            raise ApiError(401, "invalid_passkey", "Missing passkey credential ID")
        cred_row = conn.execute(
            """
            SELECT wc.id AS cred_row_id, wc.resident_id, wc.public_key_cose, wc.sign_count,
                   r.display_name, r.role, r.ha_user_id, r.is_active, r.expires_at
            FROM webauthn_credentials wc
            JOIN residents r ON r.id = wc.resident_id
            WHERE wc.credential_id_b64url = ?;
            """,
            (cred_id,),
        ).fetchone()
        if cred_row is None:
            limiter.record_failure(ip_key)
            _best_effort_audit(
                audit,
                conn,
                actor_ha_user_id=None,
                actor_resident_id=None,
                actor_display_name=ident,
                auth_channel="external_portal",
                action="auth.external_login_failed",
                entity_type="auth",
                entity_id=cred_id,
                diff={
                    "auth_method": "passkey",
                    "reason": "unknown_credential",
                    "client_ip": client_ip,
                },
            )
            raise ApiError(401, "invalid_passkey", "Unknown passkey credential")

        challenge_store = _get_challenge_store(registry)
        try:
            challenge_b64 = _extract_client_data_challenge(assertion)
            consumed = challenge_store.consume(challenge_b64, expected_flow="authenticate")
            if consumed is None:
                raise ValueError("Missing, expired, or already used authentication challenge")
            challenge_bytes, rp_id = consumed
            verified_auth = webauthn.verify_authentication_response(
                credential=assertion,
                expected_challenge=challenge_bytes,
                expected_rp_id=rp_id,
                expected_origin=_expected_origins(request, rp_id),
                credential_public_key=bytes(cred_row["public_key_cose"]),
                credential_current_sign_count=int(cred_row["sign_count"]),
            )
        except Exception as exc:
            limiter.record_failure(ip_key)
            limiter.record_failure(id_key)
            _best_effort_audit(
                audit,
                conn,
                actor_ha_user_id=cred_row["ha_user_id"],
                actor_resident_id=str(cred_row["resident_id"]),
                actor_display_name=str(cred_row["display_name"]),
                auth_channel="external_portal",
                action="auth.external_login_failed",
                entity_type="auth",
                entity_id=cred_id,
                diff={"auth_method": "passkey", "reason": str(exc), "client_ip": client_ip},
            )
            raise ApiError(401, "invalid_passkey", f"Passkey verification failed: {exc}") from exc

        with begin_immediate(conn):
            conn.execute(
                "UPDATE webauthn_credentials SET sign_count = ?, last_used_at = ? WHERE id = ?;",
                (int(verified_auth.new_sign_count), now_iso, str(cred_row["cred_row_id"])),
            )
        resident_row = cred_row
        session_auth_method = "passkey"

    assert resident_row is not None
    if int(resident_row["is_active"]) == 0:
        raise ApiError(403, "resident_inactive", "Resident account is inactive")

    if resident_row["role"] == "guest":
        exp = resident_row["expires_at"]
        if not exp or now >= parse_utc_iso(str(exp)):
            raise ApiError(403, "guest_expired", "Guest access has expired")

    limiter.reset(ip_key)
    limiter.reset(id_key)

    row_dict = dict(resident_row)
    resident_id = str(row_dict["id"]) if "id" in row_dict else str(row_dict["resident_id"])
    with begin_immediate(conn):
        _sid, raw_session, raw_csrf = create_portal_session(
            conn,
            resident_id=resident_id,
            auth_method=session_auth_method,
            user_agent=request.headers.get("user-agent"),
            client_ip=client_ip,
            now_utc=now,
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=resident_row["ha_user_id"],
            actor_resident_id=resident_id,
            actor_display_name=str(resident_row["display_name"]),
            auth_channel="external_portal",
            action="auth.external_login_succeeded",
            entity_type="resident",
            entity_id=resident_id,
            diff={"auth_method": session_auth_method, "client_ip": client_ip},
            in_existing_transaction=True,
        )

    me = AuthMeResponse(
        resident_id=resident_id,
        display_name=str(resident_row["display_name"]),
        role=resident_row["role"],
        ha_user_id=resident_row["ha_user_id"],
        auth_channel="external_portal",
        expires_at=resident_row["expires_at"],
        is_active=True,
        pending_confirmations_count=_pending_count(conn, resident_id),
        csrf_token=raw_csrf,
    )
    resp = JSONResponse(status_code=200, content=me.model_dump(mode="json"))
    _set_session_cookie(resp, raw_session)
    return resp


@router.post("/api/v1/auth/passkey/options", response_model=PasskeyOptionsResponse)
def get_passkey_options(
    request: Request,
    body: PasskeyOptionsRequest,
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
) -> PasskeyOptionsResponse:
    host = (request.headers.get("host") or request.url.hostname or "localhost").split(":", 1)[0]
    challenge_store = _get_challenge_store(registry)

    opts: Any
    if body.flow == "register":
        opts = webauthn.generate_registration_options(
            rp_id=host,
            rp_name="ShareHouse",
            user_name=body.email or "resident@sharehouse.local",
        )
    else:
        allow_creds: list[PublicKeyCredentialDescriptor] | None = None
        if body.email:
            rows = conn.execute(
                """
                SELECT wc.credential_id_b64url
                FROM webauthn_credentials wc
                JOIN residents r ON r.id = wc.resident_id
                WHERE lower(r.email) = lower(?) AND r.is_active = 1;
                """,
                (body.email.strip(),),
            ).fetchall()
            if rows:
                allow_creds = [
                    PublicKeyCredentialDescriptor(
                        id=base64url_to_bytes(str(r["credential_id_b64url"]))
                    )
                    for r in rows
                ]
        opts = webauthn.generate_authentication_options(
            rp_id=host,
            allow_credentials=allow_creds,
        )

    challenge_b64 = challenge_store.issue(opts.challenge, flow=body.flow, rp_id=host)
    opts_dict = json.loads(webauthn.options_to_json(opts))
    return PasskeyOptionsResponse(
        challenge=challenge_b64,
        rp_id=host,
        timeout_ms=60000,
        options_json=opts_dict,
    )


@router.post("/api/v1/auth/magic-link/request", status_code=202)
async def request_magic_link(
    body: MagicLinkRequest,
    conn: sqlite3.Connection = Depends(get_db_conn),
    registry: ServiceRegistry = Depends(get_service_registry),
    vault: SecretVault = Depends(get_vault),
    audit: AuditLogger = Depends(get_audit_logger),
) -> dict[str, bool]:
    # Constant-time anti-enumeration: always return 202 {"accepted": true}
    row = conn.execute(
        "SELECT id, display_name, email, role, is_active FROM residents WHERE lower(email) = lower(?);",
        (body.email.strip(),),
    ).fetchone()
    if row is not None and int(row["is_active"]) == 1 and row["email"]:
        now = datetime.now(UTC)
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        expires_iso = (now + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        raw_token = secrets.token_urlsafe(32)
        with begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO resident_invites (
                    id, resident_id, token_sha256, invite_type, assigned_role,
                    created_by_resident_id, expires_at, used_at, revoked_at, created_at
                ) VALUES (?, ?, ?, 'magic_link', ?, ?, ?, NULL, NULL, ?);
                """,
                (
                    f"ml_{uuid.uuid4().hex[:16]}",
                    str(row["id"]),
                    sha256_hex(raw_token),
                    str(row["role"]),
                    str(row["id"]),
                    expires_iso,
                    now_iso,
                ),
            )
        dispatched = False
        try:
            dispatched = await _dispatch_magic_link(
                registry,
                vault,
                to_email=str(row["email"]),
                raw_token=raw_token,
                resident_id=str(row["id"]),
            )
        except Exception:
            logger.exception("Failed to dispatch magic link for resident %s", row["id"])

        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=None,
            actor_resident_id=str(row["id"]),
            actor_display_name=str(row["display_name"]),
            auth_channel="external_portal",
            action="auth.magic_link_requested",
            entity_type="resident",
            entity_id=str(row["id"]),
            diff={"dispatched": dispatched},
        )
    return {"accepted": True}


@router.post("/api/v1/auth/magic-link/verify", response_model=AuthMeResponse)
def verify_magic_link(
    request: Request,
    body: MagicLinkVerifyRequest,
    conn: sqlite3.Connection = Depends(get_db_conn),
    audit: AuditLogger = Depends(get_audit_logger),
) -> Response:
    now = datetime.now(UTC)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    token_hash = sha256_hex(body.token)

    with begin_immediate(conn):
        inv = conn.execute(
            """
            SELECT ri.id, ri.resident_id, ri.expires_at, ri.used_at, ri.revoked_at,
                   r.display_name, r.role, r.ha_user_id, r.is_active, r.expires_at AS guest_expires_at
            FROM resident_invites ri
            JOIN residents r ON r.id = ri.resident_id
            WHERE ri.token_sha256 = ? AND ri.invite_type = 'magic_link';
            """,
            (token_hash,),
        ).fetchone()
        if inv is None:
            raise ApiError(401, "invalid_magic_link", "Invalid magic link token")
        if (
            inv["used_at"] is not None
            or inv["revoked_at"] is not None
            or now >= parse_utc_iso(str(inv["expires_at"]))
        ):
            raise ApiError(410, "magic_link_expired", "Magic link expired or already used")
        if int(inv["is_active"]) == 0:
            raise ApiError(403, "resident_inactive", "Resident account is inactive")

        conn.execute(
            "UPDATE resident_invites SET used_at = ? WHERE id = ?;",
            (now_iso, str(inv["id"])),
        )
        client_ip = request.client.host if request.client else None
        _sid, raw_session, raw_csrf = create_portal_session(
            conn,
            resident_id=str(inv["resident_id"]),
            auth_method="magic_link",
            user_agent=request.headers.get("user-agent"),
            client_ip=client_ip,
            now_utc=now,
        )
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=inv["ha_user_id"],
            actor_resident_id=str(inv["resident_id"]),
            actor_display_name=str(inv["display_name"]),
            auth_channel="external_portal",
            action="auth.external_login_succeeded",
            entity_type="resident",
            entity_id=str(inv["resident_id"]),
            diff={"auth_method": "magic_link", "client_ip": client_ip},
            in_existing_transaction=True,
        )

    me = AuthMeResponse(
        resident_id=str(inv["resident_id"]),
        display_name=str(inv["display_name"]),
        role=inv["role"],
        ha_user_id=inv["ha_user_id"],
        auth_channel="external_portal",
        expires_at=inv["guest_expires_at"],
        is_active=True,
        pending_confirmations_count=_pending_count(conn, str(inv["resident_id"])),
        csrf_token=raw_csrf,
    )
    resp = JSONResponse(status_code=200, content=me.model_dump(mode="json"))
    _set_session_cookie(resp, raw_session)
    return resp


@router.post("/api/v1/auth/logout", status_code=204)
def portal_logout(
    identity: CallerIdentity = Depends(get_caller_identity),
    conn: sqlite3.Connection = Depends(get_db_conn),
) -> Response:
    if identity.session_id:
        with begin_immediate(conn):
            conn.execute(
                "UPDATE external_sessions SET revoked_at = ? WHERE id = ?;",
                (_utc_now_iso(), identity.session_id),
            )
    resp = Response(status_code=204)
    resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return resp


@router.delete("/api/v1/auth/sessions/{resident_id}", status_code=204)
def revoke_sessions_for_resident(
    resident_id: str,
    identity: CallerIdentity = Depends(require_any_resident),
    conn: sqlite3.Connection = Depends(get_db_conn),
    auth_cache: HaCoreAuthCache = Depends(get_auth_cache),
    audit: AuditLogger = Depends(get_audit_logger),
) -> Response:
    if identity.role != "admin" and identity.resident_id != resident_id:
        raise ApiError(403, "forbidden", "Only admin or self may revoke sessions")

    with begin_immediate(conn):
        row = conn.execute(
            "SELECT id, ha_user_id FROM residents WHERE id = ?;",
            (resident_id,),
        ).fetchone()
        if row is None:
            raise ApiError(404, "resident_not_found", f"Resident {resident_id!r} not found")
        revoked_count = revoke_resident_sessions(conn, resident_id)
        if row["ha_user_id"]:
            auth_cache.invalidate(str(row["ha_user_id"]))
        _best_effort_audit(
            audit,
            conn,
            actor_ha_user_id=identity.ha_user_id,
            actor_resident_id=identity.resident_id,
            actor_display_name=identity.display_name,
            auth_channel=identity.auth_channel,
            action="auth.session_revoked",
            entity_type="resident",
            entity_id=resident_id,
            diff={"revoked_sessions": revoked_count},
            in_existing_transaction=True,
        )
    return Response(status_code=204)
