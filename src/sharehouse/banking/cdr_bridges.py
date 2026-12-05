"""Tier 2 Regulated AU CDR Bridges (BankSync, Redbark, PocketSmith, SimpleFIN) & CDR Rule 4.14 Watchdog."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx

from sharehouse.banking.base import (
    AdapterCapability,
    AdapterTier,
    AuthExpiredError,
    SyncCursor,
    TransactionSource,
    WebhookSignatureError,
)
from sharehouse.banking.dedup import compute_api_dedup_hash
from sharehouse.contracts import ServiceRegistry
from sharehouse.security.auth_portal import (
    verify_redbark_webhook_hmac,
    verify_standard_webhook_hmac,
)


def _decimal_to_cents(raw: Any) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    d = Decimal(str(raw).strip())
    return int((d * 100).quantize(Decimal("1")))


def _to_utc_z(ts: str) -> str:
    if len(ts) == 10 and ts[4] == "-":
        return f"{ts}T00:00:00Z"
    norm = ts[:-1] + "+00:00" if ts.endswith(("Z", "z")) else ts
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_cdr_tx(
    *,
    source_adapter: str,
    account_id: str,
    external_tx_id: str,
    signed_amount_cents: int,
    currency: str,
    occurred_at: str,
    settled_at: str | None,
    description: str,
    counterparty_name: str | None = None,
    running_balance_cents: int | None = None,
    payment_rail: str = "unknown",
    bpay_biller_code: str | None = None,
    bpay_crn: str | None = None,
    osko_reference: str | None = None,
    payid_hint: str | None = None,
    source_metadata: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if signed_amount_cents == 0:
        return None
    direction = "credit" if signed_amount_cents > 0 else "debit"
    amount_cents = abs(signed_amount_cents)
    return {
        "schema_version": "1.0.0",
        "event_id": str(uuid.uuid4()),
        "external_tx_id": external_tx_id,
        "dedup_hash": compute_api_dedup_hash(source_adapter, account_id, external_tx_id),
        "source_adapter": source_adapter,
        "trust_level": "authoritative_api",
        "status": "SETTLED",
        "account_id": account_id,
        "direction": direction,
        "amount_cents": amount_cents,
        "currency": currency.upper(),
        "occurred_at": _to_utc_z(occurred_at),
        "settled_at": _to_utc_z(settled_at) if settled_at else None,
        "running_balance_cents": running_balance_cents,
        "counterparty_name": counterparty_name[:256] if counterparty_name else None,
        "description": description[:1024],
        "payment_rail": payment_rail,
        "bpay_biller_code": bpay_biller_code,
        "bpay_crn": bpay_crn,
        "osko_reference": osko_reference[:280] if osko_reference else None,
        "visibility_scope": "PRIVATE_QUARANTINE",
        "payid_hint": payid_hint[:254] if payid_hint else None,
        "raw_text": description[:2048],
        "occurrence_index": 0,
        "email_auth": None,
        "upgraded_from_event_id": None,
        "source_metadata": source_metadata,
    }


class BankSyncAdapter(TransactionSource):
    """BankSync (Fiskil CDR Representative) — Standard Webhooks (whsec_) + 10 rpm REST."""

    adapter_id = "banksync"
    tier = AdapterTier.TIER_2_CDR_BRIDGE
    default_trust_level = "authoritative_api"
    capabilities = frozenset(
        {
            AdapterCapability.REALTIME_WEBHOOKS,
            AdapterCapability.INCREMENTAL_POLL,
            AdapterCapability.CONSENT_EXPIRY_TRACKING,
            AdapterCapability.FULL_280_CHAR_NPP_MEMO,
            AdapterCapability.BPAY_FIELDS_STRUCTURED,
        }
    )

    def __init__(
        self,
        *,
        api_key: str,
        webhook_secret: str = "",
        internal_account_id: str = "acct_banksync_default",
        base_url: str = "https://api.banksync.io/v1",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._webhook_secret = webhook_secret
        self._internal_account_id = internal_account_id
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client

    async def health_check(self) -> dict[str, str]:
        return {"status": "ok", "adapter": self.adapter_id}

    async def list_accounts(self) -> list[dict[str, Any]]:
        if not self._http_client:
            return []
        resp = await self._http_client.get(
            f"{self._base_url}/accounts",
            headers={"Authorization": f"Bearer {self._api_key}"},
        )
        if resp.status_code == 401:
            raise AuthExpiredError("BankSync API key invalid or expired")
        resp.raise_for_status()
        return list(resp.json().get("accounts", []))

    async def fetch_transactions(
        self,
        account_id: str,
        cursor: SyncCursor | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], SyncCursor]:
        if not self._http_client:
            return [], cursor or SyncCursor()
        params: dict[str, str] = {}
        if since is not None:
            params["since"] = _to_utc_z(since.isoformat())
        if cursor and cursor.opaque_token:
            params["cursor"] = cursor.opaque_token
        resp = await self._http_client.get(
            f"{self._base_url}/accounts/{account_id}/transactions",
            headers={"Authorization": f"Bearer {self._api_key}"},
            params=params,
        )
        if resp.status_code == 401:
            raise AuthExpiredError("BankSync API key invalid or expired")
        resp.raise_for_status()
        body = resp.json()
        events: list[dict[str, Any]] = []
        for tx in body.get("transactions", []):
            ev = _normalize_cdr_tx(
                source_adapter="banksync",
                account_id=account_id,
                external_tx_id=str(tx["id"]),
                signed_amount_cents=int(tx["amount_cents"])
                if "amount_cents" in tx
                else _decimal_to_cents(tx["amount"]),
                currency=str(tx.get("currency") or "AUD"),
                occurred_at=str(tx["occurred_at"]),
                settled_at=tx.get("settled_at"),
                description=str(tx.get("description") or ""),
                counterparty_name=tx.get("counterparty_name"),
                running_balance_cents=tx.get("running_balance_cents"),
                payment_rail=str(tx.get("payment_rail") or "unknown"),
                bpay_biller_code=tx.get("bpay_biller_code"),
                bpay_crn=tx.get("bpay_crn"),
                osko_reference=tx.get("osko_reference"),
                payid_hint=tx.get("payid_hint"),
            )
            if ev is not None:
                events.append(ev)
        return events, SyncCursor(opaque_token=body.get("next_cursor"))

    async def parse_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> list[dict[str, Any]]:
        """Verify Standard Webhooks signature BEFORE parsing JSON."""
        lower_hdr = {k.lower(): v for k, v in headers.items()}
        wh_id = lower_hdr.get("webhook-id")
        wh_ts = lower_hdr.get("webhook-timestamp")
        wh_sig = lower_hdr.get("webhook-signature")
        if not verify_standard_webhook_hmac(
            raw_body,
            webhook_id=wh_id,
            webhook_timestamp=wh_ts,
            webhook_signature=wh_sig,
            secret=self._webhook_secret,
        ):
            raise WebhookSignatureError("Invalid BankSync Standard Webhook signature")

        payload = json.loads(raw_body.decode("utf-8"))
        evt_type = str(payload.get("type") or "")
        data = payload.get("data") or {}
        if evt_type != "transactions.delta":
            return []

        events: list[dict[str, Any]] = []
        for tx in data.get("transactions", []):
            ev = _normalize_cdr_tx(
                source_adapter="banksync",
                account_id=str(tx.get("account_id") or self._internal_account_id),
                external_tx_id=str(tx["id"]),
                signed_amount_cents=int(tx["amount_cents"])
                if "amount_cents" in tx
                else _decimal_to_cents(tx["amount"]),
                currency=str(tx.get("currency") or "AUD"),
                occurred_at=str(tx["occurred_at"]),
                settled_at=tx.get("settled_at"),
                description=str(tx.get("description") or ""),
                counterparty_name=tx.get("counterparty_name"),
                running_balance_cents=tx.get("running_balance_cents"),
                payment_rail=str(tx.get("payment_rail") or "unknown"),
                bpay_biller_code=tx.get("bpay_biller_code"),
                bpay_crn=tx.get("bpay_crn"),
                osko_reference=tx.get("osko_reference"),
                payid_hint=tx.get("payid_hint"),
                source_metadata={
                    "webhook_event_id": str(wh_id or ""),
                    "webhook_event_type": evt_type,
                },
            )
            if ev is not None:
                events.append(ev)
        return events


class RedbarkAdapter(TransactionSource):
    """Redbark (Fiskil CDR Representative ADRBNK000246) — HMAC webhooks & pass-through REST."""

    adapter_id = "redbark"
    tier = AdapterTier.TIER_2_CDR_BRIDGE
    default_trust_level = "authoritative_api"
    capabilities = frozenset(
        {
            AdapterCapability.REALTIME_WEBHOOKS,
            AdapterCapability.INCREMENTAL_POLL,
            AdapterCapability.CONSENT_EXPIRY_TRACKING,
            AdapterCapability.FULL_280_CHAR_NPP_MEMO,
            AdapterCapability.BPAY_FIELDS_STRUCTURED,
        }
    )

    def __init__(
        self,
        *,
        api_key: str,
        webhook_secret: str = "",
        internal_account_id: str = "acct_redbark_default",
        base_url: str = "https://api.redbark.com/v1",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._webhook_secret = webhook_secret
        self._internal_account_id = internal_account_id
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client

    async def health_check(self) -> dict[str, str]:
        return {"status": "ok", "adapter": self.adapter_id}

    async def list_accounts(self) -> list[dict[str, Any]]:
        if not self._http_client:
            return []
        resp = await self._http_client.get(
            f"{self._base_url}/accounts",
            headers={"Authorization": f"Bearer {self._api_key}"},
        )
        resp.raise_for_status()
        return list(resp.json().get("accounts", []))

    async def fetch_transactions(
        self,
        account_id: str,
        cursor: SyncCursor | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], SyncCursor]:
        if not self._http_client:
            return [], cursor or SyncCursor()
        resp = await self._http_client.get(
            f"{self._base_url}/accounts/{account_id}/transactions",
            headers={"Authorization": f"Bearer {self._api_key}"},
        )
        resp.raise_for_status()
        events: list[dict[str, Any]] = []
        for tx in resp.json().get("transactions", []):
            ev = _normalize_cdr_tx(
                source_adapter="redbark",
                account_id=account_id,
                external_tx_id=str(tx["id"]),
                signed_amount_cents=int(tx["amount_cents"])
                if "amount_cents" in tx
                else _decimal_to_cents(tx["amount"]),
                currency=str(tx.get("currency") or "AUD"),
                occurred_at=str(tx["occurred_at"]),
                settled_at=tx.get("settled_at"),
                description=str(tx.get("description") or ""),
                counterparty_name=tx.get("counterparty_name"),
                running_balance_cents=tx.get("running_balance_cents"),
                payment_rail=str(tx.get("payment_rail") or "unknown"),
                bpay_biller_code=tx.get("bpay_biller_code"),
                bpay_crn=tx.get("bpay_crn"),
                osko_reference=tx.get("osko_reference"),
            )
            if ev is not None:
                events.append(ev)
        return events, SyncCursor()

    async def parse_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> list[dict[str, Any]]:
        sig = None
        for k, v in headers.items():
            if k.lower() == "x-redbark-signature":
                sig = v
                break
        if not verify_redbark_webhook_hmac(raw_body, sig, self._webhook_secret):
            raise WebhookSignatureError("Invalid X-Redbark-Signature")

        payload = json.loads(raw_body.decode("utf-8"))
        event_name = str(payload.get("event") or "")
        body_payload = payload.get("payload") or {}
        txs = body_payload.get("transactions") or ([body_payload] if "id" in body_payload else [])
        events: list[dict[str, Any]] = []
        for tx in txs:
            ev = _normalize_cdr_tx(
                source_adapter="redbark",
                account_id=str(tx.get("account_id") or self._internal_account_id),
                external_tx_id=str(tx["id"]),
                signed_amount_cents=int(tx["amount_cents"])
                if "amount_cents" in tx
                else _decimal_to_cents(tx["amount"]),
                currency=str(tx.get("currency") or "AUD"),
                occurred_at=str(tx["occurred_at"]),
                settled_at=tx.get("settled_at"),
                description=str(tx.get("description") or ""),
                counterparty_name=tx.get("counterparty_name"),
                running_balance_cents=tx.get("running_balance_cents"),
                payment_rail=str(tx.get("payment_rail") or "unknown"),
                bpay_biller_code=tx.get("bpay_biller_code"),
                bpay_crn=tx.get("bpay_crn"),
                osko_reference=tx.get("osko_reference"),
                source_metadata={"webhook_event_type": event_name},
            )
            if ev is not None:
                events.append(ev)
        return events


class PocketSmithAdapter(TransactionSource):
    """PocketSmith API v2 polling adapter (X-Developer-Key)."""

    adapter_id = "pocketsmith"
    tier = AdapterTier.TIER_2_CDR_BRIDGE
    default_trust_level = "authoritative_api"
    capabilities = frozenset(
        {
            AdapterCapability.INCREMENTAL_POLL,
            AdapterCapability.HISTORICAL_BACKFILL,
            AdapterCapability.CONSENT_EXPIRY_TRACKING,
        }
    )

    def __init__(
        self,
        *,
        developer_key: str,
        base_url: str = "https://api.pocketsmith.com/v2",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._developer_key = developer_key
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client

    async def health_check(self) -> dict[str, str]:
        return {"status": "ok", "adapter": self.adapter_id}

    async def list_accounts(self) -> list[dict[str, Any]]:
        if not self._http_client:
            return []
        resp = await self._http_client.get(
            f"{self._base_url}/me",
            headers={"X-Developer-Key": self._developer_key},
        )
        resp.raise_for_status()
        return []

    async def fetch_transactions(
        self,
        account_id: str,
        cursor: SyncCursor | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], SyncCursor]:
        if not self._http_client:
            return [], cursor or SyncCursor()
        params: dict[str, str] = {}
        if since is not None:
            params["start_date"] = since.date().isoformat()
        if until is not None:
            params["end_date"] = until.date().isoformat()
        resp = await self._http_client.get(
            f"{self._base_url}/transaction_accounts/{account_id}/transactions",
            headers={"X-Developer-Key": self._developer_key},
            params=params,
        )
        if resp.status_code in {401, 403}:
            raise AuthExpiredError(f"PocketSmith API auth failed ({resp.status_code})")
        resp.raise_for_status()
        events: list[dict[str, Any]] = []
        for tx in resp.json():
            amt_cents = _decimal_to_cents(tx["amount"])
            desc = " ".join(str(x) for x in (tx.get("payee"), tx.get("memo"), tx.get("note")) if x)
            ev = _normalize_cdr_tx(
                source_adapter="pocketsmith",
                account_id=account_id,
                external_tx_id=str(tx["id"]),
                signed_amount_cents=amt_cents,
                currency=str(tx.get("currency_code") or "AUD"),
                occurred_at=str(tx["date"]),
                settled_at=str(tx["date"]),
                description=desc or str(tx.get("payee") or "PocketSmith"),
                counterparty_name=tx.get("payee"),
                running_balance_cents=_decimal_to_cents(tx["closing_balance"])
                if tx.get("closing_balance") is not None
                else None,
                osko_reference=tx.get("memo"),
            )
            if ev is not None:
                events.append(ev)
        return events, SyncCursor()


class SimpleFinAdapter(TransactionSource):
    """SimpleFIN protocol adapter (supports Redbark AU SimpleFIN bridge & US/CA)."""

    adapter_id = "simplefin"
    tier = AdapterTier.TIER_2_CDR_BRIDGE
    default_trust_level = "authoritative_api"
    capabilities = frozenset({AdapterCapability.INCREMENTAL_POLL})

    def __init__(
        self,
        *,
        access_url: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._access_url = access_url.rstrip("/")
        self._http_client = http_client

    async def health_check(self) -> dict[str, str]:
        return {"status": "ok", "adapter": self.adapter_id}

    async def list_accounts(self) -> list[dict[str, Any]]:
        return []

    async def fetch_transactions(
        self,
        account_id: str,
        cursor: SyncCursor | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], SyncCursor]:
        if not self._http_client:
            return [], cursor or SyncCursor()
        resp = await self._http_client.get(f"{self._access_url}/accounts")
        resp.raise_for_status()
        events: list[dict[str, Any]] = []
        for acct in resp.json().get("accounts", []):
            curr = str(acct.get("currency") or "AUD")
            for tx in acct.get("transactions", []):
                posted_epoch = int(tx.get("posted") or 0)
                dt_iso = datetime.fromtimestamp(posted_epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                ev = _normalize_cdr_tx(
                    source_adapter="simplefin",
                    account_id=account_id,
                    external_tx_id=str(tx["id"]),
                    signed_amount_cents=_decimal_to_cents(tx["amount"]),
                    currency=curr,
                    occurred_at=dt_iso,
                    settled_at=dt_iso,
                    description=str(tx.get("description") or ""),
                    counterparty_name=tx.get("payee"),
                    osko_reference=tx.get("memo"),
                )
                if ev is not None:
                    events.append(ev)
        return events, SyncCursor()


def _determine_cdr_stage(days_remaining: int) -> tuple[str | None, str]:
    if days_remaining <= 0:
        return "expired", "critical"
    if days_remaining <= 1:
        return "1d", "critical"
    if days_remaining <= 7:
        return "7d", "warning"
    if days_remaining <= 14:
        return "14d", "info"
    if days_remaining <= 30:
        return "30d", "info"
    return None, "info"


def check_cdr_consent_watchdog(
    conn: sqlite3.Connection,
    *,
    registry: ServiceRegistry | None = None,
    today_utc: date | None = None,
) -> list[dict[str, Any]]:
    """CDR Rule 4.14 12-month consent lifecycle watchdog emitting HA events at 30/14/7/1/0 days."""
    today = today_utc or datetime.now(UTC).date()
    rows = conn.execute(
        """
        SELECT id, source_adapter, institution_name, label, connection_owner_id,
               cdr_consent_expires_at, cdr_renewal_url, last_consent_reminder_stage, status
        FROM bank_connections
        WHERE cdr_consent_expires_at IS NOT NULL
          AND status IN ('ACTIVE', 'CONSENT_EXPIRED');
        """
    ).fetchall()

    alerts: list[dict[str, Any]] = []
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    for r in rows:
        exp_str = str(r["cdr_consent_expires_at"])
        exp_dt = datetime.fromisoformat(
            exp_str[:-1] + "+00:00" if exp_str.endswith(("Z", "z")) else exp_str
        )
        days_rem = (exp_dt.date() - today).days
        stage, severity = _determine_cdr_stage(days_rem)
        if stage is None:
            continue
        if r["last_consent_reminder_stage"] == stage:
            continue

        conn_id = str(r["id"])
        new_status = "CONSENT_EXPIRED" if stage == "expired" else str(r["status"])
        conn.execute(
            """
            UPDATE bank_connections
               SET last_consent_reminder_stage = ?,
                   status = ?,
                   updated_at = ?
             WHERE id = ?;
            """,
            (stage, new_status, now_iso, conn_id),
        )

        payload = {
            "bank_connection_id": conn_id,
            "provider": str(r["source_adapter"]),
            "institution_name": str(r["institution_name"]),
            "account_label": str(r["label"]),
            "expires_at": exp_str,
            "days_remaining": max(0, days_rem),
            "reauth_url": r["cdr_renewal_url"] or "",
            "severity": severity,
        }
        alerts.append(payload)

        if registry is not None and registry.event_bus is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(
                    registry.event_bus.emit_ha_event("sharehouse_cdr_consent_expiring", payload)
                )
                actions = [
                    {
                        "action": "URI",
                        "title": "Open Renewal",
                        "uri": r["cdr_renewal_url"] or "",
                    },
                    {"action": f"SH_CDR_{conn_id}_RENEW", "title": "Mark Renewed"},
                    {"action": f"SH_CDR_{conn_id}_SNOOZE", "title": "Snooze 72h"},
                ]
                loop.create_task(
                    registry.event_bus.enqueue_actionable_notification(
                        str(r["connection_owner_id"]),
                        "CDR",
                        conn_id,
                        f"CDR Consent Expiring ({stage})",
                        f"{r['institution_name']} ({r['label']}) expires in {max(0, days_rem)} days.",
                        actions,
                    )
                )
            except RuntimeError:
                pass

    return alerts
