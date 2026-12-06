"""Tier 3B BYO-GCP Gmail API client: 7-day Testing trap guardrail, history.list & 404 resync."""

from __future__ import annotations

import base64
import hashlib
import secrets
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from sharehouse.db.engine import begin_immediate

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
DEFAULT_GMAIL_REDIRECT_URI = "http://127.0.0.1"
SEVEN_DAYS_SECONDS = 604800


class GmailAuthRevokedError(Exception):
    """Raised when Google returns invalid_grant (7-day Testing expiry or password reset)."""


@dataclass(frozen=True)
class GmailTokenStatus:
    access_token: str
    refresh_token: str | None
    refresh_token_expires_in: int | None
    testing_mode_warning: bool
    oauth_refresh_expires_at: str | None


def decode_base64url(data: str) -> bytes:
    """Decode Gmail API base64url payloads (- and _ with optional omitted padding)."""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def generate_pkce_pair() -> tuple[str, str]:
    """Generate CSPRNG PKCE (code_verifier, S256 code_challenge)."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_gmail_authorize_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    login_hint: str | None = None,
    scope: str = GMAIL_READONLY_SCOPE,
    auth_url: str = GOOGLE_AUTH_URL,
) -> str:
    """Build Google OAuth 2.0 Authorization Code + PKCE URL requesting offline refresh token."""
    params: dict[str, str] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if login_hint:
        params["login_hint"] = login_hint
    sep = "&" if "?" in auth_url else "?"
    return f"{auth_url}{sep}{urlencode(params)}"


def extract_oauth_code_and_state(code_or_redirect_url: str) -> tuple[str, str | None]:
    """Extract (code, state) from a pasted redirect URL, query string, or raw code."""
    raw = code_or_redirect_url.strip()
    if not raw:
        raise ValueError("Authorization code or redirect URL must not be empty")
    if raw.startswith(("http://", "https://")) or "code=" in raw or "error=" in raw:
        query_str = (
            urlparse(raw).query if raw.startswith(("http://", "https://")) else raw.lstrip("?")
        )
        qs = parse_qs(query_str, keep_blank_values=False)
        if "error" in qs and qs["error"]:
            raise ValueError(f"Google OAuth error: {qs['error'][0]}")
        codes = qs.get("code") or []
        if not codes or not codes[0].strip():
            raise ValueError("Authorization code not found in redirect URL")
        states = qs.get("state") or []
        state_val = states[0].strip() if states and states[0].strip() else None
        return codes[0].strip(), state_val
    return raw, None


async def exchange_or_refresh_gmail_token(
    conn: sqlite3.Connection,
    *,
    email_account_id: str,
    client_id: str,
    client_secret: str,
    refresh_token: str | None = None,
    auth_code: str | None = None,
    redirect_uri: str | None = None,
    code_verifier: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    token_url: str = GOOGLE_TOKEN_URL,
) -> GmailTokenStatus:
    """Exchange or refresh BYO-GCP Gmail OAuth2 token; enforces 7-day Testing mode warning."""
    if auth_code:
        form: dict[str, str] = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "client_secret": client_secret,
            "code": auth_code,
        }
        if redirect_uri:
            form["redirect_uri"] = redirect_uri
        if code_verifier:
            form["code_verifier"] = code_verifier
    elif refresh_token:
        # Never force prompt=consent on refresh (respects Google's 50-refresh-token cap)
        form = {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
        }
    else:
        raise ValueError("Either auth_code or refresh_token must be provided")

    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await client.post(token_url, data=form)
        payload = resp.json()
        if resp.status_code >= 400:
            err = str(payload.get("error", ""))
            if err == "invalid_grant":
                with begin_immediate(conn):
                    conn.execute(
                        "UPDATE email_accounts SET status = 'AUTH_ERROR', last_error = ? WHERE id = ?;",
                        (
                            "Google OAuth invalid_grant (Testing mode expiry or password change)",
                            email_account_id,
                        ),
                    )
                raise GmailAuthRevokedError("Gmail OAuth refresh token revoked or expired")
            resp.raise_for_status()

        raw_exp = payload.get("refresh_token_expires_in")
        exp_secs = int(raw_exp) if raw_exp is not None else None
        testing_warning = exp_secs is not None and exp_secs <= SEVEN_DAYS_SECONDS
        expires_at_iso: str | None = None
        if exp_secs is not None:
            expires_at_iso = (datetime.now(UTC) + timedelta(seconds=exp_secs)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )

        if testing_warning:
            with begin_immediate(conn):
                conn.execute(
                    """
                    UPDATE email_accounts
                       SET status = 'TOKEN_EXPIRING',
                           oauth_refresh_expires_at = ?,
                           last_error = ?
                     WHERE id = ?;
                    """,
                    (
                        expires_at_iso,
                        "GCP OAuth app is in Testing mode (7-day token expiry); publish In production (Personal Use)",
                        email_account_id,
                    ),
                )
        elif expires_at_iso is not None:
            with begin_immediate(conn):
                conn.execute(
                    "UPDATE email_accounts SET oauth_refresh_expires_at = ? WHERE id = ?;",
                    (expires_at_iso, email_account_id),
                )

        return GmailTokenStatus(
            access_token=str(payload["access_token"]),
            refresh_token=payload.get("refresh_token") or refresh_token,
            refresh_token_expires_in=exp_secs,
            testing_mode_warning=testing_warning,
            oauth_refresh_expires_at=expires_at_iso,
        )
    finally:
        if own_client:
            await client.aclose()


async def sync_gmail_history(
    conn: sqlite3.Connection,
    *,
    email_account_id: str,
    access_token: str,
    start_history_id: str | None,
    label_id: str | None,
    ingest_raw_mime_fn: Callable[[str, bytes], Awaitable[dict[str, Any]]],
    http_client: httpx.AsyncClient | None = None,
    api_base: str = GMAIL_API_BASE,
) -> dict[str, Any]:
    """Incremental users.history.list sync with HTTP 404 full resync and base64url raw MIME fetch."""
    headers = {"Authorization": f"Bearer {access_token}"}
    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=30.0)
    fetched = 0
    bills_created = 0
    bank_alerts_created = 0
    latest_history_id = start_history_id
    message_ids: list[str] = []
    need_full_resync = not bool(start_history_id)

    try:
        if start_history_id:
            params: dict[str, Any] = {
                "startHistoryId": start_history_id,
                "historyTypes": "messageAdded",
                "maxResults": 100,
            }
            if label_id:
                params["labelId"] = label_id
            resp = await client.get(
                f"{api_base.rstrip('/')}/users/me/history",
                headers=headers,
                params=params,
            )
            if resp.status_code == 404:
                need_full_resync = True
            elif resp.status_code in {429, 503}:
                retry_after = int(resp.headers.get("Retry-After", "5") or "5")
                return {
                    "messages_fetched": 0,
                    "bills_created": 0,
                    "bank_alerts_created": 0,
                    "retry_after_seconds": retry_after,
                }
            else:
                resp.raise_for_status()
                body = resp.json()
                if body.get("historyId"):
                    latest_history_id = str(body["historyId"])
                for h_item in body.get("history", []):
                    for added in h_item.get("messagesAdded", []):
                        mid = added.get("message", {}).get("id")
                        if mid:
                            message_ids.append(str(mid))

        if need_full_resync:
            list_params: dict[str, Any] = {"maxResults": 100}
            if label_id:
                list_params["labelIds"] = label_id
            list_resp = await client.get(
                f"{api_base.rstrip('/')}/users/me/messages",
                headers=headers,
                params=list_params,
            )
            list_resp.raise_for_status()
            list_body = list_resp.json()
            message_ids = [str(m["id"]) for m in list_body.get("messages", []) if m.get("id")]

        seen: set[str] = set()
        for mid in message_ids:
            if mid in seen:
                continue
            seen.add(mid)
            msg_resp = await client.get(
                f"{api_base.rstrip('/')}/users/me/messages/{mid}",
                headers=headers,
                params={"format": "raw"},
            )
            msg_resp.raise_for_status()
            msg_json = msg_resp.json()
            if msg_json.get("historyId"):
                latest_history_id = str(msg_json["historyId"])
            raw_b64url = str(msg_json.get("raw") or "")
            if not raw_b64url:
                continue
            raw_mime = decode_base64url(raw_b64url)
            res = await ingest_raw_mime_fn(label_id or "INBOX", raw_mime)
            fetched += 1
            if res.get("bill_created"):
                bills_created += 1
            if res.get("bank_alert_created"):
                bank_alerts_created += 1

        if latest_history_id:
            with begin_immediate(conn):
                conn.execute(
                    "UPDATE email_accounts SET gmail_history_id = ? WHERE id = ?;",
                    (latest_history_id, email_account_id),
                )
    finally:
        if own_client:
            await client.aclose()

    return {
        "messages_fetched": fetched,
        "bills_created": bills_created,
        "bank_alerts_created": bank_alerts_created,
        "history_id": latest_history_id,
    }
