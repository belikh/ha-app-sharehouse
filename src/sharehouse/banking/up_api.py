"""Tier 1 Up Bank API v1 adapter (PAT in vault, %2B encoding, HELD->SETTLED->DELETED, HMAC webhook, LAN poll)."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

from sharehouse.banking.base import (
    AdapterCapability,
    AdapterTier,
    AuthExpiredError,
    SyncCursor,
    TransactionSource,
    WebhookQuotaExceededError,
    WebhookSignatureError,
)
from sharehouse.banking.dedup import compute_api_dedup_hash
from sharehouse.security.auth_portal import verify_up_webhook_hmac

logger = logging.getLogger(__name__)

UP_API_BASE_URL = "https://api.up.com.au/api/v1"
MAX_UP_WEBHOOKS = 10

_BPAY_RE = re.compile(
    r"bpay\b.*?(?:biller(?:\s*code)?[:\s]*)?(\d{3,10})\b.*?(?:crn[:\s]*|ref[:\s]*)?(\d{2,20})?",
    re.IGNORECASE,
)


def _to_utc_z(dt_or_str: datetime | str) -> str:
    if isinstance(dt_or_str, str):
        norm = dt_or_str[:-1] + "+00:00" if dt_or_str.endswith(("Z", "z")) else dt_or_str
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt_or_str if dt_or_str.tzinfo is not None else dt_or_str.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_up_filter_timestamp(dt: datetime) -> str:
    """Format timestamp for Up API query filter strictly in UTC Z (never raw unencoded '+')."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def encode_up_query_params(params: Mapping[str, str | int]) -> str:
    """Encode query parameters ensuring literal '+' in ISO offsets becomes '%2B'."""
    return urlencode(params, safe="")


def _infer_up_rail_and_bpay(
    attrs: Mapping[str, Any],
) -> tuple[str, str | None, str | None]:
    desc = str(attrs.get("description") or "")
    msg = str(attrs.get("message") or "")
    raw = str(attrs.get("rawText") or "")
    blob = f"{desc} {msg} {raw}"
    lower = blob.casefold()

    biller: str | None = None
    crn: str | None = None
    if "bpay" in lower:
        m = _BPAY_RE.search(blob)
        if m:
            biller = m.group(1)
            crn = m.group(2) if m.group(2) else None
        return "bpay", biller, crn

    if attrs.get("cardPurchaseMethod") is not None:
        return "card", None, None
    if msg or "osko" in lower or "fast transfer" in lower:
        return "npp_osko", None, None
    if "payid" in lower:
        return "payid", None, None
    if "direct debit" in lower:
        return "becs_direct_debit", None, None
    if "payto" in lower:
        return "payto", None, None
    if "cover" in lower or "saver" in lower or "transfer between" in lower:
        return "internal", None, None
    return "unknown", None, None


def normalize_up_transaction(
    resource: Mapping[str, Any],
    *,
    account_id: str,
    visibility_scope: str = "PRIVATE_QUARANTINE",
) -> dict[str, Any] | None:
    """Convert an Up API v1 transaction JSON:API resource into a BankTransactionEvent dict.

    Returns None for $0.00 card-verification pre-authorisations (`valueInBaseUnits == 0`).
    """
    ext_id = str(resource["id"])
    attrs = resource.get("attributes") or {}
    amt_obj = attrs.get("amount") or {}
    base_units = amt_obj.get("valueInBaseUnits")
    if not isinstance(base_units, int) or isinstance(base_units, bool):
        raise ValueError("Up transaction missing integer valueInBaseUnits")
    if base_units == 0:
        return None

    direction = "credit" if base_units > 0 else "debit"
    amount_cents = abs(base_units)
    currency = str(amt_obj.get("currencyCode") or "AUD").upper()

    raw_status = str(attrs.get("status") or "SETTLED").upper()
    status = "HELD" if raw_status == "HELD" else "SETTLED"

    created_at = _to_utc_z(str(attrs["createdAt"]))
    settled_at: str | None = None
    if status == "SETTLED" and attrs.get("settledAt"):
        settled_at = _to_utc_z(str(attrs["settledAt"]))

    counterparty = attrs.get("description")
    message = attrs.get("message")
    osko_ref = str(message)[:280] if message else None
    raw_text = str(attrs["rawText"])[:2048] if attrs.get("rawText") else None

    if message and counterparty:
        full_desc = f"{counterparty} {message}"[:1024]
    else:
        full_desc = str(message or counterparty or "Up Transaction")[:1024]

    payment_rail, bpay_biller, bpay_crn = _infer_up_rail_and_bpay(attrs)

    provider_acct_id: str | None = None
    rels = resource.get("relationships") or {}
    acct_data = (rels.get("account") or {}).get("data") or {}
    if isinstance(acct_data, Mapping) and acct_data.get("id"):
        provider_acct_id = str(acct_data["id"])

    source_meta: dict[str, Any] = {}
    if provider_acct_id:
        source_meta["provider_account_id"] = provider_acct_id
    if attrs.get("transactionType"):
        source_meta["up_transaction_type"] = str(attrs["transactionType"])

    return {
        "schema_version": "1.0.0",
        "event_id": str(uuid.uuid4()),
        "external_tx_id": ext_id,
        "dedup_hash": compute_api_dedup_hash("up_api", account_id, ext_id),
        "source_adapter": "up_api",
        "trust_level": "authoritative_api",
        "status": status,
        "account_id": account_id,
        "direction": direction,
        "amount_cents": amount_cents,
        "currency": currency,
        "occurred_at": created_at,
        "settled_at": settled_at,
        "running_balance_cents": None,
        "counterparty_name": str(counterparty)[:256] if counterparty else None,
        "description": full_desc,
        "payment_rail": payment_rail,
        "bpay_biller_code": bpay_biller,
        "bpay_crn": bpay_crn,
        "osko_reference": osko_ref,
        "visibility_scope": visibility_scope,
        "payid_hint": None,
        "raw_text": raw_text,
        "occurrence_index": 0,
        "email_auth": None,
        "upgraded_from_event_id": None,
        "source_metadata": source_meta or None,
    }


class UpBankAdapter(TransactionSource):
    """Official Up Bank API v1 adapter (PAT auth, %2B encoding, 10-webhook guard, LAN poll)."""

    adapter_id = "up_api"
    tier = AdapterTier.TIER_1_DIRECT_API
    default_trust_level = "authoritative_api"
    capabilities = frozenset(
        {
            AdapterCapability.REALTIME_WEBHOOKS,
            AdapterCapability.INCREMENTAL_POLL,
            AdapterCapability.HISTORICAL_BACKFILL,
            AdapterCapability.PENDING_HELD_LIFECYCLE,
            AdapterCapability.FULL_280_CHAR_NPP_MEMO,
            AdapterCapability.BPAY_FIELDS_STRUCTURED,
            AdapterCapability.ZERO_COST,
        }
    )

    def __init__(
        self,
        *,
        pat_token: str,
        webhook_secret: str | None = None,
        bound_external_account_id: str | None = None,
        internal_account_id: str | None = None,
        base_url: str = UP_API_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._pat_token = pat_token
        self._webhook_secret = webhook_secret or ""
        self._bound_external_account_id = bound_external_account_id
        self._internal_account_id = internal_account_id or "acct_up_default"
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client
        self.recommended_poll_interval_minutes = 10

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._pat_token}",
            "Accept": "application/json",
        }

    async def _request(
        self,
        method: str,
        url_or_path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = url_or_path if url_or_path.startswith("http") else f"{self._base_url}{url_or_path}"
        if params:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{encode_up_query_params(params)}"

        close_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=15.0)
        try:
            resp = await client.request(
                method,
                url,
                headers=self._headers(),
                json=json_body,
            )
        finally:
            if close_client:
                await client.aclose()

        rem = resp.headers.get("X-RateLimit-Remaining")
        if rem is not None and rem.isdigit() and int(rem) <= 10:
            self.recommended_poll_interval_minutes = min(
                30, self.recommended_poll_interval_minutes * 2
            )

        if resp.status_code == 401:
            raise AuthExpiredError("Up Bank PAT is invalid or revoked (401 Unauthorized)")
        return resp

    async def health_check(self) -> dict[str, str]:
        resp = await self._request("GET", "/util/ping")
        if resp.status_code != 200:
            return {"status": "error", "detail": f"HTTP {resp.status_code}"}
        return {"status": "ok", "adapter": self.adapter_id}

    async def list_accounts(self) -> list[dict[str, Any]]:
        resp = await self._request("GET", "/accounts", params={"page[size]": 100})
        resp.raise_for_status()
        payload = resp.json()
        out: list[dict[str, Any]] = []
        for item in payload.get("data", []):
            attrs = item.get("attributes") or {}
            bal = attrs.get("balance") or {}
            acct_type_raw = str(attrs.get("accountType") or "TRANSACTIONAL").upper()
            display = str(attrs.get("displayName") or "Up Account")
            if acct_type_raw == "SAVER" and "essential" in display.casefold():
                acct_type = "ESSENTIALS_SAVER"
            elif str(attrs.get("ownershipType") or "").upper() == "JOINT":
                acct_type = "JOINT_2UP"
            elif acct_type_raw in {"TRANSACTIONAL", "SAVER"}:
                acct_type = acct_type_raw
            else:
                acct_type = "OTHER"

            out.append(
                {
                    "external_account_id": str(item["id"]),
                    "display_name": display,
                    "account_type": acct_type,
                    "ownership_type": str(attrs.get("ownershipType") or "INDIVIDUAL").upper(),
                    "currency": str(bal.get("currencyCode") or "AUD").upper(),
                    "balance_cents": bal.get("valueInBaseUnits"),
                }
            )
        return out

    async def fetch_transactions(
        self,
        account_id: str,
        cursor: SyncCursor | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], SyncCursor]:
        ext_acct = self._bound_external_account_id or account_id
        effective_since = since
        if effective_since is None and cursor is not None and cursor.last_occurred_at is not None:
            # 48h overlap guarantees capturing HELD -> SETTLED transitions
            effective_since = cursor.last_occurred_at - timedelta(hours=48)

        params: dict[str, str | int] = {"page[size]": 100}
        if effective_since is not None:
            params["filter[since]"] = format_up_filter_timestamp(effective_since)
        if until is not None:
            params["filter[until]"] = format_up_filter_timestamp(until)

        events: list[dict[str, Any]] = []
        next_url: str | None = f"/accounts/{ext_acct}/transactions"
        first = True
        latest_dt: datetime | None = cursor.last_occurred_at if cursor else None

        while next_url is not None:
            resp = await self._request("GET", next_url, params=params if first else None)
            first = False
            resp.raise_for_status()
            body = resp.json()
            for res in body.get("data", []):
                ev = normalize_up_transaction(res, account_id=account_id)
                if ev is not None:
                    events.append(ev)
                    ev_dt = datetime.fromisoformat(ev["occurred_at"].replace("Z", "+00:00"))
                    if latest_dt is None or ev_dt > latest_dt:
                        latest_dt = ev_dt
            links = body.get("links") or {}
            next_url = links.get("next")

        return events, SyncCursor(last_occurred_at=latest_dt)

    async def fetch_single_transaction(
        self,
        transaction_id: str,
        *,
        internal_account_id: str,
    ) -> dict[str, Any] | None:
        """Hydrate a transaction by Up ID, or return None if 404 (DELETED tombstone)."""
        resp = await self._request("GET", f"/transactions/{transaction_id}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        res = resp.json().get("data") or {}
        # Single-account isolation guard: drop events belonging to non-bound accounts
        if self._bound_external_account_id:
            rel_acct = (
                ((res.get("relationships") or {}).get("account") or {}).get("data") or {}
            ).get("id")
            if rel_acct and str(rel_acct) != self._bound_external_account_id:
                return None
        return normalize_up_transaction(res, account_id=internal_account_id)

    async def register_webhook(
        self,
        *,
        webhook_url: str,
        description: str = "ShareHouse HA App",
    ) -> dict[str, str]:
        """Register webhook with Up Bank 10-webhook PAT quota guard."""
        list_resp = await self._request("GET", "/webhooks", params={"page[size]": 100})
        list_resp.raise_for_status()
        existing = list_resp.json().get("data", [])
        for wh in existing:
            attrs = wh.get("attributes") or {}
            if attrs.get("url") == webhook_url:
                return {"webhook_id": str(wh["id"]), "secret_key": ""}

        if len(existing) >= MAX_UP_WEBHOOKS:
            descs = [
                str((w.get("attributes") or {}).get("description") or w["id"]) for w in existing
            ]
            raise WebhookQuotaExceededError(
                f"Up Bank PAT already has {len(existing)}/{MAX_UP_WEBHOOKS} webhooks; "
                f"delete a stale webhook first: {', '.join(descs)}"
            )

        create_resp = await self._request(
            "POST",
            "/webhooks",
            json_body={"data": {"attributes": {"url": webhook_url, "description": description}}},
        )
        create_resp.raise_for_status()
        created = create_resp.json().get("data") or {}
        attrs = created.get("attributes") or {}
        return {
            "webhook_id": str(created["id"]),
            "secret_key": str(attrs.get("secretKey") or ""),
        }

    async def ping_webhook(self, webhook_id: str) -> tuple[bool, int]:
        t0 = time.monotonic()
        resp = await self._request("POST", f"/webhooks/{webhook_id}/ping")
        latency_ms = int((time.monotonic() - t0) * 1000)
        return (200 <= resp.status_code < 300), latency_ms

    async def delete_webhook(self, webhook_id: str) -> None:
        resp = await self._request("DELETE", f"/webhooks/{webhook_id}")
        if resp.status_code not in {200, 204, 404}:
            resp.raise_for_status()

    async def parse_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> list[dict[str, Any]]:
        """Verify X-Up-Authenticity-Signature over raw bytes BEFORE JSON parsing."""
        sig = None
        for k, v in headers.items():
            if k.lower() == "x-up-authenticity-signature":
                sig = v
                break
        if not verify_up_webhook_hmac(raw_body, sig, self._webhook_secret):
            raise WebhookSignatureError("Invalid X-Up-Authenticity-Signature")

        import json

        payload = json.loads(raw_body.decode("utf-8"))
        data = payload.get("data") or {}
        attrs = data.get("attributes") or {}
        event_type = str(attrs.get("eventType") or "")
        tx_data = ((data.get("relationships") or {}).get("transaction") or {}).get("data") or {}
        tx_id = tx_data.get("id")

        if event_type == "PING" or not tx_id:
            return []

        if event_type == "TRANSACTION_DELETED":
            created_at = _to_utc_z(str(attrs.get("createdAt") or datetime.now(UTC).isoformat()))
            return [
                {
                    "schema_version": "1.0.0",
                    "event_id": str(uuid.uuid4()),
                    "external_tx_id": str(tx_id),
                    "dedup_hash": compute_api_dedup_hash(
                        "up_api", self._internal_account_id, str(tx_id)
                    ),
                    "source_adapter": "up_api",
                    "trust_level": "authoritative_api",
                    "status": "DELETED",
                    "account_id": self._internal_account_id,
                    "direction": "debit",
                    "amount_cents": 1,
                    "currency": "AUD",
                    "occurred_at": created_at,
                    "settled_at": None,
                    "running_balance_cents": None,
                    "counterparty_name": None,
                    "description": "Up transaction deleted",
                    "payment_rail": "unknown",
                    "bpay_biller_code": None,
                    "bpay_crn": None,
                    "osko_reference": None,
                    "visibility_scope": "PRIVATE_QUARANTINE",
                    "source_metadata": {"webhook_event_id": str(data.get("id") or "")},
                }
            ]

        # TRANSACTION_CREATED / TRANSACTION_SETTLED
        # Support inline transaction payload (e.g. JSON:API included[] or inline attributes)
        inline_res: dict[str, Any] | None = None
        if isinstance(tx_data, dict) and tx_data.get("attributes"):
            inline_res = tx_data
        else:
            for inc in payload.get("included") or ():
                if (
                    isinstance(inc, dict)
                    and inc.get("type") == "transactions"
                    and str(inc.get("id") or "") == str(tx_id)
                    and inc.get("attributes")
                ):
                    inline_res = inc
                    break

        if inline_res is not None:
            if self._bound_external_account_id:
                rel_acct = (
                    ((inline_res.get("relationships") or {}).get("account") or {}).get("data") or {}
                ).get("id")
                if rel_acct and str(rel_acct) != self._bound_external_account_id:
                    return []
            ev = normalize_up_transaction(inline_res, account_id=self._internal_account_id)
            return [ev] if ev is not None else []

        if self._pat_token:
            hydrated = await self.fetch_single_transaction(
                str(tx_id), internal_account_id=self._internal_account_id
            )
            return [hydrated] if hydrated is not None else []
        return []
