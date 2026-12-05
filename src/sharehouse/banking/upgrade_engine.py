"""Global 1-to-1 bipartite +/-72h / +/-3 local-day cross-source upgrade engine."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import Any
from zoneinfo import ZoneInfo

STOPWORDS: frozenset[str] = frozenset(
    {
        "osko",
        "payid",
        "payment",
        "from",
        "to",
        "transfer",
        "direct",
        "credit",
        "debit",
        "fast",
        "received",
        "deposit",
        "you",
        "bank",
        "alert",
    }
)
TAG_RE = re.compile(r"\bSH-20[0-9]{2}-(?:0[1-9]|1[0-2])-[A-Z]{2,8}(?:-[0-9]{1,6})?\b")
DATE_ONLY_ADAPTERS: frozenset[str] = frozenset({"csv_import", "pdf_import"})
MAX_INTRADAY_DELTA_SECONDS = 72 * 3600
MAX_EMPTY_PUSH_DELTA_SECONDS = 24 * 3600
AMBIGUITY_EPSILON = 0.05


def _parse_utc(ts: str) -> datetime:
    normalized = ts[:-1] + "+00:00" if ts.endswith(("Z", "z")) else ts
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp missing timezone offset: {ts!r}")
    return dt.astimezone(UTC)


def _extract_tokens(event: Mapping[str, Any]) -> set[str]:
    blob = " ".join(
        str(x)
        for x in (
            event.get("counterparty_name"),
            event.get("description"),
            event.get("osko_reference"),
        )
        if x
    )
    tokens = re.findall(r"[a-z0-9]+", blob.casefold())
    return {t for t in tokens if len(t) >= 2 and t not in STOPWORDS and not t.isdigit()}


def _extract_tags(event: Mapping[str, Any]) -> set[str]:
    blob = " ".join(str(x) for x in (event.get("description"), event.get("osko_reference")) if x)
    return set(TAG_RE.findall(blob.upper()))


def compute_ref_similarity(auth_event: Mapping[str, Any], tent_event: Mapping[str, Any]) -> float:
    """Compute reference similarity in [0.0, 1.0] between authoritative and tentative events."""
    if (
        auth_event.get("bpay_biller_code")
        and auth_event.get("bpay_biller_code") == tent_event.get("bpay_biller_code")
        and auth_event.get("bpay_crn")
        and auth_event.get("bpay_crn") == tent_event.get("bpay_crn")
    ):
        return 1.0
    if _extract_tags(auth_event) & _extract_tags(tent_event):
        return 1.0

    tok_a = _extract_tokens(auth_event)
    tok_t = _extract_tokens(tent_event)
    jaccard = (len(tok_a & tok_t) / len(tok_a | tok_t)) if (tok_a and tok_t) else 0.0
    containment = (len(tok_a & tok_t) / len(tok_t)) if tok_t else 0.0

    cp_a = str(auth_event.get("counterparty_name") or "").strip().casefold()
    cp_t = str(tent_event.get("counterparty_name") or "").strip().casefold()
    seq = SequenceMatcher(None, cp_a, cp_t).ratio() if (cp_a and cp_t) else 0.0

    return min(1.0, max(jaccard, 0.85 * containment, seq))


def match_cross_source_upgrades(
    authoritative_events: Sequence[Mapping[str, Any]],
    tentative_events: Sequence[Mapping[str, Any]],
    house_timezone: str = "Australia/Sydney",
) -> tuple[list[tuple[str, str, float]], list[tuple[str, list[str]]]]:
    """Global 1-to-1 bipartite matcher upgrading tentative events into SETTLED authoritative events.

    - Enforces strict +/-72h (259,200s) UTC window for intra-day timestamped sources.
    - Enforces +/-3 local-calendar-day window (converting tentative UTC timestamps into
      house_timezone before .date()) ONLY for date-only csv_import / pdf_import.
    - Enforces symmetric ambiguity detection (epsilon = 0.05) on both A->T and T->A
      before deterministic global greedy 1-to-1 assignment.
    Returns (upgrades[(auth_id, tent_id, score)], ambiguous[(event_id, competing_ids)]).
    """
    house_tz = ZoneInfo(house_timezone)
    settled_auth = [
        a
        for a in authoritative_events
        if a.get("trust_level") in {"authoritative_api", "authoritative_file"}
        and a.get("status") == "SETTLED"
    ]
    eligible_tent = [
        t
        for t in tentative_events
        if t.get("trust_level") in {"verified_dkim_email", "tentative_push"}
        and t.get("status", "PENDING_TENTATIVE") in {"PENDING_TENTATIVE", "HELD"}
        and t.get("superseded_by_event_id") is None
    ]

    auth_dt = {str(a["event_id"]): _parse_utc(str(a["occurred_at"])) for a in settled_auth}
    tent_dt = {str(t["event_id"]): _parse_utc(str(t["occurred_at"])) for t in eligible_tent}

    scored_edges: list[tuple[str, str, float, float]] = []
    empty_push_edges: list[tuple[str, str, float, float]] = []

    for a in settled_auth:
        a_id = str(a["event_id"])
        a_utc = auth_dt[a_id]
        is_date_only = a.get("source_adapter") in DATE_ONLY_ADAPTERS

        for t in eligible_tent:
            if (
                t["account_id"] != a["account_id"]
                or t["direction"] != a["direction"]
                or t["amount_cents"] != a["amount_cents"]
                or t["currency"] != a["currency"]
            ):
                continue

            t_id = str(t["event_id"])
            t_utc = tent_dt[t_id]
            abs_delta_s = abs((a_utc - t_utc).total_seconds())
            delta_days = abs((a_utc.date() - t_utc.astimezone(house_tz).date()).days)

            in_window = (
                (delta_days <= 3) if is_date_only else (abs_delta_s <= MAX_INTRADAY_DELTA_SECONDS)
            )
            if not in_window:
                continue

            sim = compute_ref_similarity(a, t)
            threshold = 0.40 if t["trust_level"] == "verified_dkim_email" else 0.25
            if sim >= threshold:
                scored_edges.append((a_id, t_id, sim, abs_delta_s))
            elif t["trust_level"] == "tentative_push" and not _extract_tokens(t):
                in_1d = (
                    (delta_days <= 1)
                    if is_date_only
                    else (abs_delta_s <= MAX_EMPTY_PUSH_DELTA_SECONDS)
                )
                if in_1d:
                    empty_push_edges.append((a_id, t_id, 0.0, abs_delta_s))

    edges_by_a: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
    edges_by_t: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
    for edge in scored_edges:
        edges_by_a[edge[0]].append(edge)
        edges_by_t[edge[1]].append(edge)

    ambiguous: list[tuple[str, list[str]]] = []
    ambiguous_a: set[str] = set()
    ambiguous_t: set[str] = set()

    for a_id in sorted(edges_by_a):
        cand = sorted(edges_by_a[a_id], key=lambda e: (-e[2], e[3], e[1]))
        if len(cand) >= 2 and (cand[0][2] - cand[1][2]) <= AMBIGUITY_EPSILON:
            best_score = cand[0][2]
            competing_t = sorted(e[1] for e in cand if (best_score - e[2]) <= AMBIGUITY_EPSILON)
            ambiguous_a.add(a_id)
            ambiguous.append((a_id, competing_t))

    for t_id in sorted(edges_by_t):
        cand = sorted(edges_by_t[t_id], key=lambda e: (-e[2], e[3], e[0]))
        if len(cand) >= 2 and (cand[0][2] - cand[1][2]) <= AMBIGUITY_EPSILON:
            best_score = cand[0][2]
            competing_a = sorted(e[0] for e in cand if (best_score - e[2]) <= AMBIGUITY_EPSILON)
            ambiguous_t.add(t_id)
            ambiguous.append((t_id, competing_a))

    used_a: set[str] = set()
    used_t: set[str] = set()
    upgrades: list[tuple[str, str, float]] = []

    unambiguous_edges = [
        e for e in scored_edges if e[0] not in ambiguous_a and e[1] not in ambiguous_t
    ]
    unambiguous_edges.sort(key=lambda e: (-e[2], e[3], e[0], e[1]))

    for a_id, t_id, score, _ in unambiguous_edges:
        if a_id in used_a or t_id in used_t:
            continue
        used_a.add(a_id)
        used_t.add(t_id)
        upgrades.append((a_id, t_id, round(score, 4)))

    rem_push = [
        e
        for e in empty_push_edges
        if e[0] not in used_a
        and e[0] not in ambiguous_a
        and e[1] not in used_t
        and e[1] not in ambiguous_t
    ]
    push_by_a: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
    push_by_t: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
    for edge in rem_push:
        push_by_a[edge[0]].append(edge)
        push_by_t[edge[1]].append(edge)

    push_ambig_a: set[str] = set()
    push_ambig_t: set[str] = set()
    for a_id in sorted(push_by_a):
        if len(push_by_a[a_id]) > 1:
            push_ambig_a.add(a_id)
            ambiguous.append((a_id, sorted(e[1] for e in push_by_a[a_id])))
    for t_id in sorted(push_by_t):
        if len(push_by_t[t_id]) > 1:
            push_ambig_t.add(t_id)
            ambiguous.append((t_id, sorted(e[0] for e in push_by_t[t_id])))

    auth_by_id = {str(a["event_id"]): a for a in settled_auth}
    for a_id, t_id, _, _ in sorted(rem_push, key=lambda e: (e[3], e[0], e[1])):
        if a_id in push_ambig_a or t_id in push_ambig_t or a_id in used_a or t_id in used_t:
            continue
        a = auth_by_id[a_id]
        a_utc = auth_dt[a_id]
        is_date_only = a.get("source_adapter") in DATE_ONLY_ADAPTERS
        same_key_auth = [
            str(other["event_id"])
            for other in settled_auth
            if other["account_id"] == a["account_id"]
            and other["direction"] == a["direction"]
            and other["amount_cents"] == a["amount_cents"]
            and other["currency"] == a["currency"]
            and (
                abs((auth_dt[str(other["event_id"])].date() - a_utc.date()).days) <= 1
                if is_date_only
                else abs((auth_dt[str(other["event_id"])] - a_utc).total_seconds())
                <= MAX_EMPTY_PUSH_DELTA_SECONDS
            )
        ]
        if len(same_key_auth) == 1:
            used_a.add(a_id)
            used_t.add(t_id)
            upgrades.append((a_id, t_id, 0.0))
        else:
            ambiguous.append((t_id, sorted(same_key_auth)))

    return upgrades, ambiguous


def row_to_matcher_dict(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    return {
        "event_id": str(row["event_id"]),
        "source_adapter": str(row["source_adapter"]),
        "trust_level": str(row["trust_level"]),
        "status": str(row["status"]),
        "account_id": str(row["account_id"]),
        "direction": str(row["direction"]),
        "amount_cents": int(row["amount_cents"]),
        "currency": str(row["currency"]),
        "occurred_at": str(row["occurred_at"]),
        "counterparty_name": row["counterparty_name"],
        "description": str(row["description"]),
        "osko_reference": row["osko_reference"],
        "bpay_biller_code": row["bpay_biller_code"],
        "bpay_crn": row["bpay_crn"],
        "superseded_by_event_id": row["superseded_by_event_id"],
    }


def run_cross_source_upgrade_pass(
    conn: sqlite3.Connection,
    *,
    account_id: str | None = None,
    house_timezone: str = "Australia/Sydney",
    now_iso: str | None = None,
) -> tuple[list[tuple[str, str, float]], list[tuple[str, list[str]]]]:
    """Run global 1-to-1 cross-source upgrades on persisted DB rows inside an open transaction."""
    ts_now = now_iso or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    acct_filter = "AND account_id = ?" if account_id else ""
    params: tuple[Any, ...] = (account_id,) if account_id else ()

    auth_rows = conn.execute(
        f"""
        SELECT event_id, source_adapter, trust_level, status, account_id, direction,
               amount_cents, currency, occurred_at, counterparty_name, description,
               osko_reference, bpay_biller_code, bpay_crn, superseded_by_event_id
        FROM bank_transactions
        WHERE trust_level IN ('authoritative_api', 'authoritative_file')
          AND status = 'SETTLED'
          AND upgraded_from_event_id IS NULL
          {acct_filter};
        """,
        params,
    ).fetchall()

    tent_rows = conn.execute(
        f"""
        SELECT event_id, source_adapter, trust_level, status, account_id, direction,
               amount_cents, currency, occurred_at, counterparty_name, description,
               osko_reference, bpay_biller_code, bpay_crn, superseded_by_event_id
        FROM bank_transactions
        WHERE trust_level IN ('verified_dkim_email', 'tentative_push')
          AND status IN ('PENDING_TENTATIVE', 'HELD')
          AND superseded_by_event_id IS NULL
          AND reconciliation_status != 'SUPERSEDED_NOOP'
          {acct_filter};
        """,
        params,
    ).fetchall()

    if not auth_rows or not tent_rows:
        return [], []

    auth_dicts = [row_to_matcher_dict(r) for r in auth_rows]
    tent_dicts = [row_to_matcher_dict(r) for r in tent_rows]
    upgrades, ambiguous = match_cross_source_upgrades(
        auth_dicts, tent_dicts, house_timezone=house_timezone
    )

    for auth_id, tent_id, _score in upgrades:
        # Mark auth as upgraded from tentative, and mark tentative as SUPERSEDED_NOOP
        conn.execute(
            """
            UPDATE bank_transactions
               SET upgraded_from_event_id = ?,
                   updated_at = ?
             WHERE event_id = ? AND upgraded_from_event_id IS NULL;
            """,
            (tent_id, ts_now, auth_id),
        )
        conn.execute(
            """
            UPDATE bank_transactions
               SET superseded_by_event_id = ?,
                   reconciliation_status = 'SUPERSEDED_NOOP',
                   updated_at = ?
             WHERE event_id = ? AND superseded_by_event_id IS NULL;
            """,
            (auth_id, ts_now, tent_id),
        )
    return upgrades, ambiguous
