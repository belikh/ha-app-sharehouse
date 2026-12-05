"""Tier 2 Microsoft Graph Mail API client: RFC 8628 Device Code Flow & messages/delta."""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from sharehouse.db.engine import begin_immediate
from sharehouse.security.vault import SecretVault

MS_GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
MS_OAUTH_AUTHORITY = "https://login.microsoftonline.com/common/oauth2/v2.0"
MS_GRAPH_SCOPES = "Mail.Read offline_access"


class MsGraphAuthError(Exception):
    """Raised when Microsoft Graph authorization is expired or revoked (invalid_grant)."""


class MsGraphDeviceCodeExpiredError(Exception):
    """Raised when a pending RFC 8628 device code expires (HTTP 410)."""


@dataclass(frozen=True)
class DeviceCodeChallenge:
    device_code: str
    user_code: str
    verification_uri: str
    expires_in_seconds: int
    interval_seconds: int


def _save_graph_delta_link(
    conn: sqlite3.Connection,
    email_account_id: str,
    folder_id: str,
    delta_link: str | None,
) -> None:
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO imap_watermarks (
                email_account_id, mailbox, uidvalidity, last_uid, graph_delta_link, last_synced_at
            ) VALUES (?, ?, 0, 0, ?, ?)
            ON CONFLICT(email_account_id, mailbox) DO UPDATE SET
                graph_delta_link = excluded.graph_delta_link,
                last_synced_at = excluded.last_synced_at;
            """,
            (email_account_id, folder_id, delta_link, now_iso),
        )


def _get_graph_delta_link(
    conn: sqlite3.Connection,
    email_account_id: str,
    folder_id: str,
) -> str | None:
    row = conn.execute(
        """
        SELECT graph_delta_link FROM imap_watermarks
        WHERE email_account_id = ? AND mailbox = ?;
        """,
        (email_account_id, folder_id),
    ).fetchone()
    if row is None:
        return None
    val = row["graph_delta_link"]
    return str(val) if val else None


async def start_device_code_flow(
    *,
    client_id: str,
    http_client: httpx.AsyncClient | None = None,
    authority: str = MS_OAUTH_AUTHORITY,
) -> DeviceCodeChallenge:
    """Initiate RFC 8628 Device Authorization Grant for Outlook/M365 (Mail.Read + offline_access)."""
    url = f"{authority.rstrip('/')}/devicecode"
    data = {"client_id": client_id, "scope": MS_GRAPH_SCOPES}
    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await client.post(url, data=data)
        resp.raise_for_status()
        payload = resp.json()
        return DeviceCodeChallenge(
            device_code=str(payload["device_code"]),
            user_code=str(payload["user_code"]),
            verification_uri=str(payload["verification_uri"]),
            expires_in_seconds=int(payload.get("expires_in", 900)),
            interval_seconds=int(payload.get("interval", 5)),
        )
    finally:
        if own_client:
            await client.aclose()


async def poll_device_code_token(
    *,
    client_id: str,
    device_code: str,
    vault: SecretVault,
    account_id: str,
    http_client: httpx.AsyncClient | None = None,
    authority: str = MS_OAUTH_AUTHORITY,
) -> dict[str, Any]:
    """Poll token endpoint; returns {status: 'authorization_pending'} or vaults refresh token."""
    url = f"{authority.rstrip('/')}/token"
    data = {
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        "client_id": client_id,
        "device_code": device_code,
    }
    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await client.post(url, data=data)
        payload = resp.json()
        if resp.status_code >= 400:
            err = str(payload.get("error", ""))
            if err in {"authorization_pending", "slow_down"}:
                return {"status": "authorization_pending"}
            if err == "expired_token":
                raise MsGraphDeviceCodeExpiredError("Microsoft Graph device code expired")
            raise MsGraphAuthError(payload.get("error_description") or err or "OAuth error")

        refresh_token = str(payload.get("refresh_token") or "")
        access_token = str(payload.get("access_token") or "")
        if not refresh_token:
            raise MsGraphAuthError("Missing refresh_token in MS Graph token response")

        secret_id = f"sec_msgraph_{account_id}"
        try:
            vault.rotate_secret(secret_id, plaintext_value=refresh_token)
        except Exception:
            vault.create_secret(
                category="email_oauth",
                label=f"MS Graph Refresh Token ({account_id})",
                plaintext_value=refresh_token,
                secret_id=secret_id,
            )
        return {
            "status": "authorized",
            "vault_secret_id": secret_id,
            "access_token": access_token,
        }
    finally:
        if own_client:
            await client.aclose()


async def refresh_ms_graph_access_token(
    conn: sqlite3.Connection,
    *,
    email_account_id: str,
    client_id: str,
    refresh_token: str,
    vault: SecretVault | None = None,
    vault_secret_id: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    authority: str = MS_OAUTH_AUTHORITY,
) -> str:
    """Exchange a vaulted 90-day sliding refresh token for a fresh MS Graph access token."""
    url = f"{authority.rstrip('/')}/token"
    data = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token,
        "scope": MS_GRAPH_SCOPES,
    }
    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=20.0)
    try:
        resp = await client.post(url, data=data)
        payload = resp.json()
        if resp.status_code >= 400:
            err = str(payload.get("error", ""))
            if err == "invalid_grant":
                with begin_immediate(conn):
                    conn.execute(
                        "UPDATE email_accounts SET status = 'AUTH_ERROR', last_error = ? WHERE id = ?;",
                        (
                            "Microsoft Graph refresh token revoked/expired (invalid_grant)",
                            email_account_id,
                        ),
                    )
                raise MsGraphAuthError("Microsoft Graph refresh token expired or revoked")
            raise MsGraphAuthError(
                payload.get("error_description") or err or "OAuth refresh failed"
            )

        access_token = str(payload.get("access_token") or "")
        if not access_token:
            raise MsGraphAuthError("Missing access_token in MS Graph refresh response")
        new_refresh = str(payload.get("refresh_token") or "")
        if new_refresh and vault is not None and vault_secret_id:
            vault.rotate_secret(vault_secret_id, plaintext_value=new_refresh)
        return access_token
    finally:
        if own_client:
            await client.aclose()


async def sync_ms_graph_delta(
    conn: sqlite3.Connection,
    *,
    email_account_id: str,
    folder_id: str,
    access_token: str,
    ingest_raw_mime_fn: Callable[[str, bytes], Awaitable[dict[str, Any]]],
    http_client: httpx.AsyncClient | None = None,
    graph_base_url: str = MS_GRAPH_BASE_URL,
) -> dict[str, int]:
    """Incremental messages/delta sync with 410 Gone resync & 429 Retry-After handling."""
    headers = {"Authorization": f"Bearer {access_token}"}
    delta_link = _get_graph_delta_link(conn, email_account_id, folder_id)
    next_url = (
        delta_link or f"{graph_base_url.rstrip('/')}/me/mailFolders/{folder_id}/messages/delta"
    )

    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=30.0)
    fetched = 0
    bills_created = 0
    bank_alerts_created = 0
    resynced_after_410 = False

    try:
        while next_url:
            resp = await client.get(next_url, headers=headers)
            if resp.status_code == 410 and not resynced_after_410:
                resynced_after_410 = True
                _save_graph_delta_link(conn, email_account_id, folder_id, None)
                next_url = f"{graph_base_url.rstrip('/')}/me/mailFolders/{folder_id}/messages/delta"
                continue
            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", "5") or "5")
                return {
                    "messages_fetched": fetched,
                    "bills_created": bills_created,
                    "bank_alerts_created": bank_alerts_created,
                    "retry_after_seconds": retry_after,
                }
            if resp.status_code == 401:
                raise MsGraphAuthError("Microsoft Graph access token rejected (401)")
            resp.raise_for_status()

            page = resp.json()
            for msg_obj in page.get("value", []):
                msg_id = str(msg_obj.get("id") or "")
                if not msg_id or msg_obj.get("@removed"):
                    continue
                mime_resp = await client.get(
                    f"{graph_base_url.rstrip('/')}/me/messages/{msg_id}/$value",
                    headers=headers,
                )
                mime_resp.raise_for_status()
                res = await ingest_raw_mime_fn(folder_id, mime_resp.content)
                fetched += 1
                if res.get("bill_created"):
                    bills_created += 1
                if res.get("bank_alert_created"):
                    bank_alerts_created += 1

            if page.get("@odata.deltaLink"):
                _save_graph_delta_link(
                    conn, email_account_id, folder_id, str(page["@odata.deltaLink"])
                )
                next_url = ""
            else:
                next_url = str(page.get("@odata.nextLink") or "")
    finally:
        if own_client:
            await client.aclose()

    return {
        "messages_fetched": fetched,
        "bills_created": bills_created,
        "bank_alerts_created": bank_alerts_created,
    }
