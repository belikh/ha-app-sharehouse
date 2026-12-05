"""Tier 3A Cloudflare Email Workers client: R2/KV outbound poll & HMAC webhook verifier."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

CLOUDFLARE_MAX_MIME_BYTES = 25 * 1024 * 1024  # 25 MiB hard ceiling
REPLAY_WINDOW_SECONDS = 300


class CloudflareWebhookError(Exception):
    """Structured error for Cloudflare Email Worker webhook verification."""

    def __init__(self, status_code: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


def verify_cloudflare_webhook_signature(
    *,
    raw_body: bytes,
    signature_header: str | None,
    timestamp_header: str | None,
    secret: str,
    now_epoch: int | None = None,
    max_bytes: int = CLOUDFLARE_MAX_MIME_BYTES,
) -> None:
    """Verify X-ShareHouse-Signature HMAC-SHA256, +-300s timestamp replay, and 25 MiB cap."""
    if len(raw_body) > max_bytes:
        raise CloudflareWebhookError(
            413,
            "payload_too_large",
            "Cloudflare email payload exceeds 25 MiB MIME limit",
        )
    if not signature_header or not timestamp_header:
        raise CloudflareWebhookError(
            401,
            "invalid_webhook_signature",
            "Missing X-ShareHouse-Signature or X-ShareHouse-Timestamp header",
        )
    try:
        ts = int(timestamp_header.strip())
    except ValueError as exc:
        raise CloudflareWebhookError(
            401, "invalid_webhook_signature", "Invalid X-ShareHouse-Timestamp"
        ) from exc

    now = int(time.time()) if now_epoch is None else now_epoch
    if abs(now - ts) > REPLAY_WINDOW_SECONDS:
        raise CloudflareWebhookError(
            401,
            "webhook_timestamp_expired",
            "Cloudflare webhook timestamp outside +/-300s replay window",
        )

    signed_payload = f"{ts}.".encode("ascii") + raw_body
    expected_hex = hmac.new(
        secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()
    provided = signature_header.strip().removeprefix("sha256=").lower()
    if not hmac.compare_digest(provided, expected_hex):
        raise CloudflareWebhookError(
            401,
            "invalid_webhook_signature",
            "Invalid X-ShareHouse-Signature HMAC-SHA256",
        )


async def poll_r2_kv_queue(
    *,
    queue_base_url: str,
    api_token: str,
    ingest_raw_mime_fn: Callable[[str, bytes], Awaitable[dict[str, Any]]],
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, int]:
    """Pull pending MIME payloads from a Cloudflare Worker R2/KV queue and ack them."""
    headers = {"Authorization": f"Bearer {api_token}"}
    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=30.0)
    fetched = 0
    bills_created = 0
    bank_alerts_created = 0

    try:
        list_resp = await client.get(f"{queue_base_url.rstrip('/')}/messages", headers=headers)
        list_resp.raise_for_status()
        items = list_resp.json().get("messages", [])
        for item in items:
            key = str(item.get("key") or "")
            if not key:
                continue
            msg_resp = await client.get(
                f"{queue_base_url.rstrip('/')}/messages/{key}", headers=headers
            )
            msg_resp.raise_for_status()
            if len(msg_resp.content) > CLOUDFLARE_MAX_MIME_BYTES:
                continue
            res = await ingest_raw_mime_fn("CLOUDFLARE_R2", msg_resp.content)
            fetched += 1
            if res.get("bill_created"):
                bills_created += 1
            if res.get("bank_alert_created"):
                bank_alerts_created += 1
            await client.delete(f"{queue_base_url.rstrip('/')}/messages/{key}", headers=headers)
    finally:
        if own_client:
            await client.aclose()

    return {
        "messages_fetched": fetched,
        "bills_created": bills_created,
        "bank_alerts_created": bank_alerts_created,
    }
