"""Listener B (:8098) External Portal auth, header stripping, CSRF, rate-limit & webhook HMAC."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sharehouse.security.auth_ingress import HaCoreAuthCache, HaUserRecord

if TYPE_CHECKING:
    from sharehouse.config import RuntimeOptions

_STRIP_INGRESS_HEADERS = frozenset(
    {
        b"x-remote-user-id",
        b"x-remote-user-name",
        b"x-remote-user-display-name",
        b"x-ingress-path",
    }
)

_PORTAL_SECURITY_HEADERS: list[tuple[bytes, bytes]] = [
    (
        b"content-security-policy",
        b"default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'self'",
    ),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
]

_PASSWORD_HASHER = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=1)

SESSION_IDLE_TTL = timedelta(days=7)
SESSION_ABSOLUTE_TTL = timedelta(days=30)
SESSION_COOKIE_NAME = "sh_session"


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    return _PASSWORD_HASHER.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bool(_PASSWORD_HASHER.verify(password_hash, password))
    except VerifyMismatchError:
        return False
    except Exception:
        return False


class PortalIsolationMiddleware:
    """Pure ASGI middleware for :8098 stripping X-Remote-User-* & adding security headers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        cleaned_headers = [
            (k, v)
            for (k, v) in (scope.get("headers") or [])
            if k.lower() not in _STRIP_INGRESS_HEADERS
        ]
        scope["headers"] = cleaned_headers
        state = scope.setdefault("state", {})
        state["listener"] = "portal"
        state["ingress_path"] = None

        async def _send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                existing = {k.lower() for k, _ in headers}
                for hk, hv in _PORTAL_SECURITY_HEADERS:
                    if hk not in existing:
                        headers.append((hk, hv))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send_with_security_headers)


class TokenBucketRateLimiter:
    """Bounded sliding-window rate limiter (5 failed attempts / 15 min per key)."""

    def __init__(
        self,
        max_attempts: int = 5,
        window_seconds: int = 900,
        max_keys: int = 10000,
    ) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._attempts: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, bucket: deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

    def _evict_stale(self, now: float) -> None:
        stale_keys: list[str] = []
        for k, bucket in self._attempts.items():
            self._prune(bucket, now)
            if not bucket:
                stale_keys.append(k)
        for k in stale_keys:
            self._attempts.pop(k, None)
        while len(self._attempts) >= self.max_keys:
            self._attempts.popitem(last=False)

    def is_limited(self, key: str, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        with self._lock:
            bucket = self._attempts.get(key)
            if bucket is None:
                return False
            self._prune(bucket, ts)
            if not bucket:
                self._attempts.pop(key, None)
                return False
            return len(bucket) >= self.max_attempts

    def record_failure(self, key: str, now: float | None = None) -> int:
        ts = time.monotonic() if now is None else now
        with self._lock:
            bucket = self._attempts.get(key)
            if bucket is None:
                if len(self._attempts) >= self.max_keys:
                    self._evict_stale(ts)
                bucket = deque()
                self._attempts[key] = bucket
            else:
                self._attempts.move_to_end(key)
            self._prune(bucket, ts)
            bucket.append(ts)
            return len(bucket)

    def reset(self, key: str) -> None:
        with self._lock:
            self._attempts.pop(key, None)


def create_portal_session(
    conn: sqlite3.Connection,
    *,
    resident_id: str,
    auth_method: str,
    user_agent: str | None = None,
    client_ip: str | None = None,
    now_utc: datetime | None = None,
) -> tuple[str, str, str]:
    """Insert SHA-256 hashed external_sessions row; returns (session_id, raw_cookie, raw_csrf)."""
    now = now_utc or datetime.now(UTC)
    session_id = f"sess_{secrets.token_hex(16)}"
    raw_session = secrets.token_urlsafe(32)
    raw_csrf = secrets.token_urlsafe(32)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    idle_iso = (now + SESSION_IDLE_TTL).strftime("%Y-%m-%dT%H:%M:%SZ")
    abs_iso = (now + SESSION_ABSOLUTE_TTL).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn.execute(
        """
        INSERT INTO external_sessions (
            id, resident_id, session_token_sha256, csrf_token_sha256,
            auth_method, user_agent, client_ip, last_seen_at,
            idle_expires_at, absolute_expires_at, revoked_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?);
        """,
        (
            session_id,
            resident_id,
            sha256_hex(raw_session),
            sha256_hex(raw_csrf),
            auth_method,
            user_agent,
            client_ip,
            now_iso,
            idle_iso,
            abs_iso,
            now_iso,
        ),
    )
    return session_id, raw_session, raw_csrf


def revoke_resident_sessions(
    conn: sqlite3.Connection,
    resident_id: str,
    *,
    now_utc: datetime | None = None,
) -> int:
    now_iso = (now_utc or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur = conn.execute(
        "UPDATE external_sessions SET revoked_at = ? WHERE resident_id = ? AND revoked_at IS NULL;",
        (now_iso, resident_id),
    )
    return int(cur.rowcount)


def verify_origin_or_referer(
    *,
    origin: str | None,
    referer: str | None,
    host: str | None,
) -> bool:
    """Validate Origin/Referer matches Host when provided on mutating :8098 requests."""
    if not origin and not referer:
        return True
    if not host:
        return False
    expected_netloc = host.lower()
    if origin:
        parsed = urlparse(origin)
        if parsed.netloc.lower() != expected_netloc:
            return False
    if referer:
        parsed_ref = urlparse(referer)
        if parsed_ref.netloc.lower() != expected_netloc:
            return False
    return True


async def verify_ha_auth_api(
    *,
    username: str,
    password: str,
    options: RuntimeOptions,
    auth_cache: HaCoreAuthCache,
    http_client: httpx.AsyncClient | None = None,
) -> HaUserRecord | None:
    """Verify HA credentials via POST http://supervisor/auth using X-Supervisor-Token ONLY."""
    if not options.ha_auth_api_enabled or not options.supervisor_token:
        return None
    url = f"{options.supervisor_url.rstrip('/')}/auth"
    headers = {"X-Supervisor-Token": options.supervisor_token}
    payload = {"username": username, "password": password}

    close_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=5.0)
    try:
        resp = await client.post(url, headers=headers, json=payload)
    finally:
        if close_client:
            await client.aclose()

    if resp.status_code != 200:
        return None

    # Mandatory post-auth resolution & active-flag verification against config/auth/list
    ha_user = await auth_cache.find_by_username(username, force_refresh=True)
    if ha_user is None or not ha_user.is_active:
        return None
    return ha_user


# ---------------------------------------------------------------------------
# Webhook HMAC-SHA256 verification helpers (raw unparsed HTTP body bytes)
# ---------------------------------------------------------------------------


def verify_up_webhook_hmac(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    """Up Bank API v1 X-Up-Authenticity-Signature (hex HMAC-SHA256 over raw body)."""
    if not signature_header or not secret:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.lower(), signature_header.strip().lower())


def verify_redbark_webhook_hmac(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    """Redbark X-Redbark-Signature (hex HMAC-SHA256 over raw body)."""
    if not signature_header or not secret:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    sig = signature_header.strip()
    if sig.lower().startswith("sha256="):
        sig = sig[7:]
    return hmac.compare_digest(expected.lower(), sig.lower())


def verify_standard_webhook_hmac(
    raw_body: bytes,
    *,
    webhook_id: str | None,
    webhook_timestamp: str | None,
    webhook_signature: str | None,
    secret: str,
    max_age_seconds: int = 300,
    now_epoch: float | None = None,
) -> bool:
    """Standard Webhooks (BankSync): whsec_-stripped Base64 secret, +/-300s, v1,<b64>."""
    if not (webhook_id and webhook_timestamp and webhook_signature and secret):
        return False
    try:
        ts = int(webhook_timestamp.strip())
    except ValueError:
        return False
    now = time.time() if now_epoch is None else now_epoch
    if abs(now - ts) > max_age_seconds:
        return False

    key_str = secret[6:] if secret.startswith("whsec_") else secret
    try:
        key_bytes = base64.b64decode(key_str)
    except Exception:
        return False

    signed_payload = f"{webhook_id}.{ts}.".encode() + raw_body
    expected_b64 = base64.b64encode(
        hmac.new(key_bytes, signed_payload, hashlib.sha256).digest()
    ).decode("ascii")

    for part in webhook_signature.strip().split():
        if "," not in part:
            continue
        version, sig_b64 = part.split(",", 1)
        if version == "v1" and hmac.compare_digest(expected_b64, sig_b64):
            return True
    return False


def verify_cloudflare_webhook_hmac(
    raw_body: bytes,
    *,
    signature_header: str | None,
    timestamp_header: str | None,
    secret: str,
    max_age_seconds: int = 300,
    now_epoch: float | None = None,
) -> bool:
    """Cloudflare Email Workers X-ShareHouse-Signature + X-ShareHouse-Timestamp (+/-300s)."""
    if not (signature_header and timestamp_header and secret):
        return False
    try:
        ts = int(timestamp_header.strip())
    except ValueError:
        return False
    now = time.time() if now_epoch is None else now_epoch
    if abs(now - ts) > max_age_seconds:
        return False

    signed_payload = f"{ts}.".encode() + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    sig = signature_header.strip()
    if sig.lower().startswith("sha256="):
        sig = sig[7:]
    return hmac.compare_digest(expected.lower(), sig.lower())


def verify_webauthn_available() -> dict[str, Any]:
    """Return metadata confirming webauthn library is available for passkey flows."""
    import webauthn

    return {"webauthn_version": getattr(webauthn, "__version__", "2.x")}
