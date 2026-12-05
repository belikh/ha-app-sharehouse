"""Deterministic SHA-256 deduplication hash builders for all 11 banking adapters."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any


def normalize_description(text: str) -> str:
    """Normalize description preserving punctuation while collapsing whitespace."""
    s = unicodedata.normalize("NFKC", text)
    s = re.sub(r"[\u200b\ufeff\x00-\x1f\x7f]", "", s)
    return re.sub(r"\s+", " ", s.strip()).casefold()


def compute_api_dedup_hash(source_adapter: str, account_id: str, external_tx_id: str) -> str:
    """Canonical SHA-256 dedup_hash for authoritative API and OFX/QFX (<FITID>) sources."""
    canonical = f"{source_adapter.strip()}|{account_id.strip()}|{external_tx_id.strip()}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_file_dedup_hashes(
    account_id: str,
    chronological_rows: Sequence[Mapping[str, Any]],
) -> list[tuple[str, int]]:
    """Compute composite running-balance + occurrence_index hashes over oldest-first rows.

    Each row must contain:
      - iso_date ('YYYY-MM-DD')
      - direction ('credit'|'debit')
      - amount_cents (int > 0)
      - description (str)
      - running_balance_cents (int | None)

    Returns list of (dedup_hash, occurrence_index).
    """
    counts: dict[tuple[str, str, str, str, str], int] = {}
    out: list[tuple[str, int]] = []
    acct = account_id.strip()
    for row in chronological_rows:
        amount = int(row["amount_cents"])
        signed_cents = amount if row["direction"] == "credit" else -amount
        norm_desc = normalize_description(str(row["description"]))
        running_bal = row.get("running_balance_cents")
        bal_token = "NONE" if running_bal is None else str(int(running_bal))
        key = (acct, str(row["iso_date"]), str(signed_cents), norm_desc, bal_token)
        occ_idx = counts.get(key, 0)
        counts[key] = occ_idx + 1
        canonical = f"{key[0]}|{key[1]}|{key[2]}|{key[3]}|{key[4]}|{occ_idx}"
        out.append((hashlib.sha256(canonical.encode("utf-8")).hexdigest(), occ_idx))
    return out


def compute_alert_dedup_hash(account_id: str, message_id: str) -> str:
    """Canonical dedup_hash for email_alert events keyed on email_auth.message_id."""
    canonical = f"email_alert|{account_id.strip()}|{message_id.strip()}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_mobile_push_dedup_hash(
    source_adapter: str,
    account_id: str,
    occurred_at_utc: str,
    direction: str,
    amount_cents: int,
    description: str,
) -> str:
    """Canonical dedup_hash for android_notification / ios_shortcut events."""
    signed_cents = amount_cents if direction == "credit" else -amount_cents
    norm_desc = normalize_description(description)
    normalized_ts = (
        occurred_at_utc[:-1] + "+00:00" if occurred_at_utc.endswith(("Z", "z")) else occurred_at_utc
    )
    dt = datetime.fromisoformat(normalized_ts)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp missing timezone offset: {occurred_at_utc!r}")
    ts_sec = dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    canonical = f"{source_adapter.strip()}|{account_id.strip()}|{ts_sec}|{signed_cents}|{norm_desc}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
