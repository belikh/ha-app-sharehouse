"""NPP/Osko/PayID memo parser, pruned Branch-and-Bound subset-sum, BPAY/BECS/PayTo & arrears reconciliation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, cast

from sharehouse.contracts import ServiceRegistry
from sharehouse.schemas.common import AuditAuthChannel
from sharehouse.security.audit import AuditLogger

SH_TAG_RE = re.compile(
    r"\bSH-(?P<year>20[0-9]{2})-(?P<month>0[1-9]|1[0-2])-(?P<cat>[A-Z]{2,8})(?:-(?P<bill_id>[0-9]{1,6}))?\b"
)
SH_TRUNCATED_18_RE = re.compile(
    r"SH-(?P<year>20[0-9]{2})-(?P<month>0[1-9]|1[0-2])-(?P<cat_prefix>[A-Z]{2,})$"
)
BRACKET_ALIAS_RE = re.compile(
    r"\[(?P<alias>RENT|ELEC|ELECTRICITY|PWR|GAS|WATER|WTR|NET|INTERNET|NBN|RATES|CNCL|INS|SUB|STRM|SUPP|CONS|GROC|OTHER|BILLS|ALL)\]"
)

CATEGORY_ALIAS_MAP: dict[str, str] = {
    "RENT": "rent",
    "ELEC": "electricity",
    "ELECTRICITY": "electricity",
    "PWR": "electricity",
    "GAS": "gas",
    "WATER": "water",
    "WTR": "water",
    "NET": "internet",
    "INTERNET": "internet",
    "NBN": "internet",
    "RATES": "council_rates",
    "CNCL": "council_rates",
    "INS": "insurance",
    "SUB": "streaming",
    "STRM": "streaming",
    "SUPP": "consumables",
    "CONS": "consumables",
    "GROC": "consumables",
    "OTHER": "other",
    "BILLS": "*",
    "ALL": "*",
}


@dataclass(frozen=True)
class ParsedNppMemo:
    categories: frozenset[str]
    explicit_bill_ids: tuple[str, ...]
    raw_tags: tuple[str, ...]
    becs_truncated: bool


@dataclass(frozen=True)
class OpenCharge:
    charge_id: str
    category: str
    due_date: date
    remaining_cents: int
    bill_id: str = ""


def parse_npp_memo(memo: str | None) -> ParsedNppMemo:
    """Parse 280-char NPP/Osko SH-YYYY-MM-CAT, [ALIAS], and 18-char BECS fallback."""
    if not memo:
        return ParsedNppMemo(frozenset(), (), (), False)

    upper = memo.strip().upper()
    cats: set[str] = set()
    bill_ids: list[str] = []
    tags: list[str] = []

    for m in SH_TAG_RE.finditer(upper):
        tags.append(m.group(0))
        cat_token = m.group("cat")
        if cat_token in CATEGORY_ALIAS_MAP:
            cats.add(CATEGORY_ALIAS_MAP[cat_token])
        else:
            # Unique prefix match on CATEGORY_ALIAS_MAP keys
            matched_cats = {
                v for k, v in CATEGORY_ALIAS_MAP.items() if k.startswith(cat_token) and v != "*"
            }
            if len(matched_cats) == 1:
                cats.update(matched_cats)
        if m.group("bill_id"):
            bill_ids.append(m.group("bill_id"))

    for m in BRACKET_ALIAS_RE.finditer(upper):
        alias = m.group("alias")
        if alias in CATEGORY_ALIAS_MAP:
            cats.add(CATEGORY_ALIAS_MAP[alias])

    becs_truncated = False
    if len(memo.strip()) == 18:
        trunc_m = SH_TRUNCATED_18_RE.search(upper)
        if trunc_m:
            becs_truncated = True
            pref = trunc_m.group("cat_prefix")
            matched_cats = {
                v for k, v in CATEGORY_ALIAS_MAP.items() if k.startswith(pref) and v != "*"
            }
            if len(matched_cats) == 1:
                cats.update(matched_cats)

    return ParsedNppMemo(
        categories=frozenset(cats),
        explicit_bill_ids=tuple(bill_ids),
        raw_tags=tuple(tags),
        becs_truncated=becs_truncated,
    )


def _normalize_name(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", text.casefold())).strip()


def attribute_resident_sender(
    conn: sqlite3.Connection,
    *,
    payid_hint: str | None,
    counterparty_name: str | None,
) -> tuple[str | None, float, str]:
    """Fail-closed resident sender attribution hierarchy.

    1. Exact payid_hint match.
    2. Exact normalized match against bank_sender_aliases / full_name / display_name.
    3. Fuzzy similarity (>= 0.95 auto-attribute; 0.85..0.94 HITL).
    4. Unknown -> (None, 0.0, 'unknown_sender').
    """
    residents = conn.execute(
        """
        SELECT id, display_name, full_name, aliases_json, bank_sender_aliases_json,
               payid_value, role, is_active
        FROM residents
        WHERE is_active = 1 OR role = 'former_tenant';
        """
    ).fetchall()

    if payid_hint:
        norm_hint = payid_hint.strip().casefold()
        for r in residents:
            pv = r["payid_value"]
            if pv and str(pv).strip().casefold() == norm_hint:
                return str(r["id"]), 1.0, "exact_payid"

    if not counterparty_name or not counterparty_name.strip():
        return None, 0.0, "unknown_sender"

    norm_cp = _normalize_name(counterparty_name)
    if not norm_cp:
        return None, 0.0, "unknown_sender"

    # Exact alias / name match
    exact_matches: list[str] = []
    for r in residents:
        candidates: list[str] = [str(r["full_name"]), str(r["display_name"])]
        for col in ("bank_sender_aliases_json", "aliases_json"):
            raw = r[col]
            if raw:
                parsed = json.loads(str(raw))
                if isinstance(parsed, list):
                    candidates.extend(str(x) for x in parsed if x)
        if any(_normalize_name(c) == norm_cp for c in candidates):
            exact_matches.append(str(r["id"]))

    if len(exact_matches) == 1:
        return exact_matches[0], 1.0, "exact_alias"
    if len(exact_matches) > 1:
        return None, 0.0, "ambiguous_sender_alias"

    # Fuzzy similarity
    scored: list[tuple[float, str]] = []
    for r in residents:
        candidates = [str(r["full_name"]), str(r["display_name"])]
        raw_aliases = r["bank_sender_aliases_json"]
        if raw_aliases:
            parsed = json.loads(str(raw_aliases))
            if isinstance(parsed, list):
                candidates.extend(str(x) for x in parsed if x)
        best = max(
            (
                SequenceMatcher(None, norm_cp, _normalize_name(c)).ratio()
                for c in candidates
                if _normalize_name(c)
            ),
            default=0.0,
        )
        if best >= 0.85:
            scored.append((best, str(r["id"])))

    if not scored:
        return None, 0.0, "unknown_sender"

    scored.sort(key=lambda x: (-x[0], x[1]))
    top_score, top_id = scored[0]
    if len(scored) >= 2 and (top_score - scored[1][0]) < 0.05:
        return None, top_score, "ambiguous_fuzzy_sender"
    if top_score >= 0.95:
        return top_id, round(top_score, 4), "fuzzy_auto"
    return top_id, round(top_score, 4), "fuzzy_hitl"


def match_lump_sum(
    paid_cents: int,
    open_charges: list[OpenCharge],
    memo_categories: set[str] | frozenset[str] | None = None,
    max_overpayment_cents: int = 500,
    max_charges: int = 20,
    max_nodes: int = 50_000,
) -> dict[str, Any]:
    """Pruned Branch-and-Bound subset-sum matcher over strictly positive open charges."""
    if paid_cents <= 0 or max_overpayment_cents < 0:
        return {
            "outcome": "UNMATCHED_HITL",
            "charges": [],
            "overpayment_credit_cents": 0,
            "candidates": [],
        }
    if not open_charges or any(c.remaining_cents <= 0 for c in open_charges):
        return {
            "outcome": "UNMATCHED_HITL",
            "charges": [],
            "overpayment_credit_cents": 0,
            "candidates": [],
        }
    if len(open_charges) > max_charges:
        return {
            "outcome": "AMBIGUOUS_HITL",
            "charges": [],
            "overpayment_credit_cents": 0,
            "candidates": [],
        }

    cats = {m for m in (memo_categories or set()) if m != "*"}
    ordered = sorted(
        open_charges,
        key=lambda c: (0 if c.category in cats else 1, c.due_date, c.charge_id),
    )
    n = len(ordered)
    suffix = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] + ordered[i].remaining_cents

    exact_solutions: list[list[OpenCharge]] = []
    overpay_solutions: list[list[OpenCharge]] = []
    low_bound = max(1, paid_cents - max_overpayment_cents)
    nodes = 0
    budget_exceeded = False

    def dfs(idx: int, current_sum: int, chosen: list[OpenCharge]) -> None:
        nonlocal nodes, budget_exceeded
        if budget_exceeded:
            return
        nodes += 1
        if nodes > max_nodes:
            budget_exceeded = True
            return
        if current_sum > paid_cents or current_sum + suffix[idx] < low_bound:
            return
        if idx == n:
            if not chosen:
                return
            if current_sum == paid_cents:
                exact_solutions.append(list(chosen))
            elif low_bound <= current_sum < paid_cents:
                overpay_solutions.append(list(chosen))
            return
        chosen.append(ordered[idx])
        dfs(idx + 1, current_sum + ordered[idx].remaining_cents, chosen)
        chosen.pop()
        dfs(idx + 1, current_sum, chosen)

    dfs(0, 0, [])
    if budget_exceeded:
        return {
            "outcome": "AMBIGUOUS_HITL",
            "charges": [],
            "overpayment_credit_cents": 0,
            "candidates": [],
        }

    def disambiguate(cands: list[list[OpenCharge]]) -> list[list[OpenCharge]]:
        if not cats:
            return cands
        full_match = [s for s in cands if cats.issubset({c.category for c in s})]
        if full_match:
            return full_match
        return [s for s in cands if cats & {c.category for c in s}]

    if exact_solutions:
        cands = disambiguate(exact_solutions)
        if len(cands) == 1:
            return {
                "outcome": "AUTO_MATCH_EXACT",
                "charges": cands[0],
                "overpayment_credit_cents": 0,
                "candidates": cands,
            }
        return {
            "outcome": "AMBIGUOUS_HITL",
            "charges": [],
            "overpayment_credit_cents": 0,
            "candidates": cands or exact_solutions,
        }

    if overpay_solutions:
        cands = disambiguate(overpay_solutions)
        if len(cands) == 1:
            matched = cands[0]
            credit = paid_cents - sum(c.remaining_cents for c in matched)
            return {
                "outcome": "AUTO_MATCH_OVERPAYMENT",
                "charges": matched,
                "overpayment_credit_cents": credit,
                "candidates": cands,
            }
        return {
            "outcome": "AMBIGUOUS_HITL",
            "charges": [],
            "overpayment_credit_cents": 0,
            "candidates": cands or overpay_solutions,
        }

    return {
        "outcome": "UNMATCHED_HITL",
        "charges": [],
        "overpayment_credit_cents": 0,
        "candidates": [],
    }


def _add_au_business_days(start: date, business_days: int) -> date:
    cur = start
    added = 0
    while added < business_days:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            added += 1
    return cur


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fire_ha_event(
    registry: ServiceRegistry | None, event_type: str, payload: dict[str, Any]
) -> None:
    if registry is None or registry.event_bus is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(registry.event_bus.emit_ha_event(event_type, payload))


def _fallback_post_payment_inflow(
    conn: sqlite3.Connection,
    *,
    house_id: str,
    resident_id: str,
    amount_cents: int,
    currency: str,
    effective_date: str,
    actor_user_id: str,
    bank_account_id: str | None,
    bank_tx_event_id: str | None,
    bill_id: str | None,
    memo: str,
    idempotency_key: str,
) -> str:
    """Balanced fallback posting when LedgerService (M2) is not loaded in isolated unit tests."""
    existing = conn.execute(
        "SELECT id FROM journal_entries WHERE idempotency_key = ?;", (idempotency_key,)
    ).fetchone()
    if existing is not None:
        return str(existing["id"])

    num_row = conn.execute(
        "SELECT COALESCE(MAX(entry_number), 0) + 1 AS next_num FROM journal_entries WHERE house_id = ?;",
        (house_id,),
    ).fetchone()
    entry_num = int(num_row["next_num"]) if num_row is not None else 1
    je_id = f"je_{uuid.uuid4().hex}"
    now_iso = _utc_now_iso()

    conn.execute(
        """
        INSERT INTO journal_entries (
            id, house_id, entry_number, entry_type, is_posted, reverses_entry_id,
            bill_id, bank_tx_event_id, idempotency_key, currency, base_currency,
            fx_numerator, fx_denominator, effective_date, posted_at_utc,
            created_by_ha_user_id, memo
        ) VALUES (?, ?, ?, 'PAYMENT_INFLOW', 0, NULL, ?, ?, ?, ?, ?, 1, 1, ?, ?, ?, ?);
        """,
        (
            je_id,
            house_id,
            entry_num,
            bill_id,
            bank_tx_event_id,
            idempotency_key,
            currency,
            currency,
            effective_date,
            now_iso,
            actor_user_id,
            memo,
        ),
    )
    conn.execute(
        """
        INSERT INTO ledger_lines (
            id, journal_entry_id, account_code, resident_id, vendor_id,
            bank_account_id, debit_cents, credit_cents, cent_debt_delta_micro_units, memo
        ) VALUES (?, ?, '1010', NULL, NULL, ?, ?, 0, 0, ?);
        """,
        (f"ll_{uuid.uuid4().hex}", je_id, bank_account_id, amount_cents, memo),
    )
    conn.execute(
        """
        INSERT INTO ledger_lines (
            id, journal_entry_id, account_code, resident_id, vendor_id,
            bank_account_id, debit_cents, credit_cents, cent_debt_delta_micro_units, memo
        ) VALUES (?, ?, '1100', ?, NULL, NULL, 0, ?, 0, ?);
        """,
        (f"ll_{uuid.uuid4().hex}", je_id, resident_id, amount_cents, memo),
    )
    conn.execute("UPDATE journal_entries SET is_posted = 1 WHERE id = ?;", (je_id,))
    return je_id


def _fallback_post_vendor_payment(
    conn: sqlite3.Connection,
    *,
    house_id: str,
    vendor_id: str | None,
    bill_id: str,
    amount_cents: int,
    currency: str,
    effective_date: str,
    actor_user_id: str,
    bank_account_id: str | None,
    bank_tx_event_id: str | None,
    credit_resident_id: str | None,
    memo: str,
    idempotency_key: str,
    settled_base_amount_cents: int | None = None,
) -> str:
    existing = conn.execute(
        "SELECT id FROM journal_entries WHERE idempotency_key = ?;", (idempotency_key,)
    ).fetchone()
    if existing is not None:
        return str(existing["id"])

    num_row = conn.execute(
        "SELECT COALESCE(MAX(entry_number), 0) + 1 AS next_num FROM journal_entries WHERE house_id = ?;",
        (house_id,),
    ).fetchone()
    entry_num = int(num_row["next_num"]) if num_row is not None else 1
    je_id = f"je_{uuid.uuid4().hex}"
    now_iso = _utc_now_iso()
    eff_settled = (
        settled_base_amount_cents if settled_base_amount_cents is not None else amount_cents
    )
    fx_delta = eff_settled - amount_cents

    conn.execute(
        """
        INSERT INTO journal_entries (
            id, house_id, entry_number, entry_type, is_posted, reverses_entry_id,
            bill_id, bank_tx_event_id, idempotency_key, currency, base_currency,
            fx_numerator, fx_denominator, effective_date, posted_at_utc,
            created_by_ha_user_id, memo
        ) VALUES (?, ?, ?, 'VENDOR_PAYMENT', 0, NULL, ?, ?, ?, ?, ?, 1, 1, ?, ?, ?, ?);
        """,
        (
            je_id,
            house_id,
            entry_num,
            bill_id,
            bank_tx_event_id,
            idempotency_key,
            currency,
            currency,
            effective_date,
            now_iso,
            actor_user_id,
            memo,
        ),
    )
    conn.execute(
        """
        INSERT INTO ledger_lines (
            id, journal_entry_id, account_code, resident_id, vendor_id,
            bank_account_id, debit_cents, credit_cents, cent_debt_delta_micro_units, memo
        ) VALUES (?, ?, '2010', NULL, ?, NULL, ?, 0, 0, ?);
        """,
        (f"ll_{uuid.uuid4().hex}", je_id, vendor_id, amount_cents, memo),
    )
    if credit_resident_id is not None:
        conn.execute(
            """
            INSERT INTO ledger_lines (
                id, journal_entry_id, account_code, resident_id, vendor_id,
                bank_account_id, debit_cents, credit_cents, cent_debt_delta_micro_units, memo
            ) VALUES (?, ?, '1100', ?, NULL, NULL, 0, ?, 0, ?);
            """,
            (f"ll_{uuid.uuid4().hex}", je_id, credit_resident_id, eff_settled, memo),
        )
    else:
        conn.execute(
            """
            INSERT INTO ledger_lines (
                id, journal_entry_id, account_code, resident_id, vendor_id,
                bank_account_id, debit_cents, credit_cents, cent_debt_delta_micro_units, memo
            ) VALUES (?, ?, '1010', NULL, NULL, ?, 0, ?, 0, ?);
            """,
            (f"ll_{uuid.uuid4().hex}", je_id, bank_account_id, eff_settled, memo),
        )
    if fx_delta > 0:
        conn.execute(
            """
            INSERT INTO ledger_lines (
                id, journal_entry_id, account_code, resident_id, vendor_id,
                bank_account_id, debit_cents, credit_cents, cent_debt_delta_micro_units, memo
            ) VALUES (?, ?, '3900', NULL, NULL, NULL, ?, 0, 0, ?);
            """,
            (f"ll_{uuid.uuid4().hex}", je_id, fx_delta, "FX settlement clearing delta"),
        )
    elif fx_delta < 0:
        conn.execute(
            """
            INSERT INTO ledger_lines (
                id, journal_entry_id, account_code, resident_id, vendor_id,
                bank_account_id, debit_cents, credit_cents, cent_debt_delta_micro_units, memo
            ) VALUES (?, ?, '3900', NULL, NULL, NULL, 0, ?, 0, ?);
            """,
            (f"ll_{uuid.uuid4().hex}", je_id, abs(fx_delta), "FX settlement clearing delta"),
        )
    conn.execute("UPDATE journal_entries SET is_posted = 1 WHERE id = ?;", (je_id,))
    return je_id


def _get_resident_operational_balance(conn: sqlite3.Connection, resident_id: str) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(ll.debit_cents), 0) - COALESCE(SUM(ll.credit_cents), 0) AS bal
        FROM ledger_lines ll
        JOIN journal_entries je ON je.id = ll.journal_entry_id
        WHERE je.is_posted = 1 AND ll.account_code = '1100' AND ll.resident_id = ?;
        """,
        (resident_id,),
    ).fetchone()
    return int(row["bal"]) if row is not None else 0


def confirm_reconciliation(
    conn: sqlite3.Connection,
    *,
    transaction_event_id: str,
    link_type: str,
    bill_ids: Sequence[str] = (),
    bill_split_ids: Sequence[str] = (),
    resident_id: str | None = None,
    overpayment_credit_cents: int = 0,
    settled_base_amount_cents: int | None = None,
    fx_clearing_delta_cents: int = 0,
    confirmed_by_resident_id: str,
    actor_user_id: str = "system:bank_reconciler",
    auth_channel: AuditAuthChannel = "ingress",
    registry: ServiceRegistry | None = None,
    audit: AuditLogger | None = None,
) -> dict[str, Any]:
    """Confirm a bank transaction match, seal balanced ledger entry, and emit HA event."""
    tx = conn.execute(
        """
        SELECT bt.*, ba.bank_connection_id, ba.account_mode, bc.house_id
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE bt.event_id = ?;
        """,
        (transaction_event_id,),
    ).fetchone()
    if tx is None:
        raise KeyError(f"Transaction {transaction_event_id!r} not found")
    if str(tx["status"]) in {"HELD", "PENDING_TENTATIVE"} and str(tx["trust_level"]) in {
        "unverified_quarantine",
        "tentative_push",
    }:
        raise ValueError(f"Cannot confirm ledger settlement on {tx['trust_level']} event")

    house_id = str(tx["house_id"])
    amount_cents = int(tx["amount_cents"])
    currency = str(tx["currency"])
    effective_date = str(tx["settled_at"] or tx["occurred_at"])[:10]
    now_iso = _utc_now_iso()
    idem_key = f"recon:{transaction_event_id}:{link_type}"

    je_id: str
    settled_bill_ids = list(bill_ids)
    settled_charge_ids = list(bill_split_ids)
    ha_event_emitted_by_ledger = False

    if link_type in {
        "RESIDENT_INFLOW",
        "LUMP_SUM_SPLIT",
        "OVERPAYMENT_CREDIT",
        "MOVE_OUT_SETTLEMENT",
    }:
        if not resident_id:
            raise ValueError("resident_id is required for resident inflow reconciliation")
        if registry is not None and registry.ledger is not None:
            je_id = registry.ledger.post_payment_inflow(
                conn,
                house_id=house_id,
                resident_id=resident_id,
                amount_cents=amount_cents,
                currency=currency,
                effective_date=effective_date,
                actor_user_id=actor_user_id,
                auth_channel=auth_channel,
                bank_account_id=str(tx["account_id"]),
                bank_tx_event_id=transaction_event_id,
                bill_id=settled_bill_ids[0] if settled_bill_ids else None,
                memo=str(tx["osko_reference"] or tx["description"])[:280],
                idempotency_key=idem_key,
            )
            ha_event_emitted_by_ledger = True
        else:
            je_id = _fallback_post_payment_inflow(
                conn,
                house_id=house_id,
                resident_id=resident_id,
                amount_cents=amount_cents,
                currency=currency,
                effective_date=effective_date,
                actor_user_id=actor_user_id,
                bank_account_id=str(tx["account_id"]),
                bank_tx_event_id=transaction_event_id,
                bill_id=settled_bill_ids[0] if settled_bill_ids else None,
                memo=str(tx["osko_reference"] or tx["description"])[:280],
                idempotency_key=idem_key,
            )

        # Mark matched bill_splits as PAID
        for sp_id in settled_charge_ids:
            sp_row = conn.execute(
                "SELECT id, bill_id, share_cents FROM bill_splits WHERE id = ?;", (sp_id,)
            ).fetchone()
            if sp_row is not None:
                if str(sp_row["bill_id"]) not in settled_bill_ids:
                    settled_bill_ids.append(str(sp_row["bill_id"]))
                conn.execute(
                    """
                    UPDATE bill_splits
                       SET paid_cents = share_cents,
                           status = 'PAID',
                           settled_at = ?,
                           updated_at = ?
                     WHERE id = ?;
                    """,
                    (now_iso, now_iso, sp_id),
                )
    elif link_type in {"BILL_SETTLEMENT", "AUTOPAY_REIMBURSEMENT"}:
        if not settled_bill_ids:
            raise ValueError("bill_ids is required for vendor bill settlement")
        primary_bill = conn.execute(
            "SELECT * FROM bills WHERE id = ?;", (settled_bill_ids[0],)
        ).fetchone()
        if primary_bill is None:
            raise KeyError(f"Bill {settled_bill_ids[0]!r} not found")
        vendor_id = str(primary_bill["vendor_id"]) if primary_bill["vendor_id"] else None
        credit_res: str | None = None
        if link_type == "AUTOPAY_REIMBURSEMENT":
            credit_res = resident_id or (
                str(primary_bill["paid_by_resident_id"])
                if primary_bill["paid_by_resident_id"]
                else None
            )
            if not credit_res:
                raise ValueError(
                    "resident_id or bill.paid_by_resident_id is required for AUTOPAY_REIMBURSEMENT"
                )

        handled_bill_status_by_ledger = False
        if (
            link_type != "AUTOPAY_REIMBURSEMENT"
            and registry is not None
            and registry.ledger is not None
            and vendor_id is not None
        ):
            if settled_base_amount_cents is not None:
                je_id = cast(Any, registry.ledger).post_vendor_payment(
                    conn,
                    house_id=house_id,
                    vendor_id=vendor_id,
                    bill_id=settled_bill_ids[0],
                    amount_cents=amount_cents,
                    currency=currency,
                    effective_date=effective_date,
                    actor_user_id=actor_user_id,
                    auth_channel=auth_channel,
                    bank_account_id=str(tx["account_id"]),
                    bank_tx_event_id=transaction_event_id,
                    memo=str(tx["description"])[:280],
                    idempotency_key=idem_key,
                    settled_base_amount_cents=settled_base_amount_cents,
                )
            else:
                je_id = registry.ledger.post_vendor_payment(
                    conn,
                    house_id=house_id,
                    vendor_id=vendor_id,
                    bill_id=settled_bill_ids[0],
                    amount_cents=amount_cents,
                    currency=currency,
                    effective_date=effective_date,
                    actor_user_id=actor_user_id,
                    auth_channel=auth_channel,
                    bank_account_id=str(tx["account_id"]),
                    bank_tx_event_id=transaction_event_id,
                    memo=str(tx["description"])[:280],
                    idempotency_key=idem_key,
                )
            handled_bill_status_by_ledger = True
        else:
            je_id = _fallback_post_vendor_payment(
                conn,
                house_id=house_id,
                vendor_id=vendor_id,
                bill_id=settled_bill_ids[0],
                amount_cents=amount_cents,
                currency=currency,
                effective_date=effective_date,
                actor_user_id=actor_user_id,
                bank_account_id=str(tx["account_id"]),
                bank_tx_event_id=transaction_event_id,
                credit_resident_id=credit_res,
                memo=str(tx["description"])[:280],
                idempotency_key=idem_key,
                settled_base_amount_cents=settled_base_amount_cents,
            )

        if not handled_bill_status_by_ledger:
            for bid in settled_bill_ids:
                b_row = conn.execute(
                    """
                    SELECT status, base_splittable_principal_cents,
                           new_charges_cents, adjustments_credits_cents, personal_excluded_cents
                    FROM bills WHERE id = ?;
                    """,
                    (bid,),
                ).fetchone()
                if b_row is not None and str(b_row["status"]) in {
                    "APPROVED",
                    "PARTIALLY_PAID",
                    "DISPUTED",
                }:
                    paid_row = conn.execute(
                        """
                        SELECT COALESCE(SUM(ll.debit_cents), 0) AS paid_sum
                        FROM ledger_lines ll
                        JOIN journal_entries je ON je.id = ll.journal_entry_id
                        WHERE je.bill_id = ? AND je.is_posted = 1
                          AND je.entry_type = 'VENDOR_PAYMENT'
                          AND ll.account_code = '2010';
                        """,
                        (bid,),
                    ).fetchone()
                    total_paid = int(paid_row["paid_sum"]) if paid_row is not None else amount_cents
                    expected_total = (
                        int(b_row["base_splittable_principal_cents"])
                        if b_row["base_splittable_principal_cents"] is not None
                        else (
                            int(b_row["new_charges_cents"])
                            + int(b_row["adjustments_credits_cents"])
                            - int(b_row["personal_excluded_cents"])
                        )
                    )
                    new_status = "PAID" if total_paid >= expected_total else "PARTIALLY_PAID"
                    conn.execute(
                        "UPDATE bills SET status = ?, updated_at = ? WHERE id = ?;",
                        (new_status, now_iso, bid),
                    )
    else:
        # KITTY_CONTRIBUTION or other direct link
        je_id = _fallback_post_payment_inflow(
            conn,
            house_id=house_id,
            resident_id=resident_id or confirmed_by_resident_id,
            amount_cents=amount_cents,
            currency=currency,
            effective_date=effective_date,
            actor_user_id=actor_user_id,
            bank_account_id=str(tx["account_id"]),
            bank_tx_event_id=transaction_event_id,
            bill_id=settled_bill_ids[0] if settled_bill_ids else None,
            memo=str(tx["description"])[:280],
            idempotency_key=idem_key,
        )

    # IMPORTANT: Insert/update CONFIRMED reconciliation_links BEFORE updating bank_transactions
    # visibility_scope to SHARED_HOUSE so trg_bank_transactions_mixed_dkim_quarantine_update allows it.
    conn.execute(
        """
        UPDATE reconciliation_links
           SET match_status = 'CONFIRMED',
               journal_entry_id = ?,
               confirmed_by_resident_id = ?,
               confirmed_at = ?,
               updated_at = ?
         WHERE bank_tx_event_id = ? AND match_status IN ('PROPOSED_HITL', 'AUTO_MATCHED');
        """,
        (je_id, confirmed_by_resident_id, now_iso, now_iso, transaction_event_id),
    )
    existing_conf = conn.execute(
        "SELECT 1 FROM reconciliation_links WHERE bank_tx_event_id = ? AND match_status = 'CONFIRMED';",
        (transaction_event_id,),
    ).fetchone()
    if existing_conf is None:
        if settled_charge_ids:
            for sp_id in settled_charge_ids:
                sp_row = conn.execute(
                    "SELECT bill_id, share_cents FROM bill_splits WHERE id = ?;", (sp_id,)
                ).fetchone()
                conn.execute(
                    """
                    INSERT INTO reconciliation_links (
                        id, bank_tx_event_id, link_type, bill_id, bill_split_id, resident_id,
                        journal_entry_id, matched_amount_cents, settled_base_amount_cents,
                        fx_clearing_delta_cents, match_confidence, match_status,
                        match_reason, confirmed_by_resident_id, confirmed_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, 'CONFIRMED', ?, ?, ?, ?, ?);
                    """,
                    (
                        f"rl_{uuid.uuid4().hex}",
                        transaction_event_id,
                        link_type,
                        str(sp_row["bill_id"]) if sp_row else None,
                        sp_id,
                        resident_id,
                        je_id,
                        int(sp_row["share_cents"]) if sp_row else amount_cents,
                        settled_base_amount_cents,
                        fx_clearing_delta_cents,
                        "Confirmed reconciliation",
                        confirmed_by_resident_id,
                        now_iso,
                        now_iso,
                        now_iso,
                    ),
                )
        else:
            conn.execute(
                """
                INSERT INTO reconciliation_links (
                    id, bank_tx_event_id, link_type, bill_id, bill_split_id, resident_id,
                    journal_entry_id, matched_amount_cents, settled_base_amount_cents,
                    fx_clearing_delta_cents, match_confidence, match_status,
                    match_reason, confirmed_by_resident_id, confirmed_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, 1.0, 'CONFIRMED', ?, ?, ?, ?, ?);
                """,
                (
                    f"rl_{uuid.uuid4().hex}",
                    transaction_event_id,
                    link_type,
                    settled_bill_ids[0] if settled_bill_ids else None,
                    resident_id,
                    je_id,
                    amount_cents,
                    settled_base_amount_cents,
                    fx_clearing_delta_cents,
                    "Confirmed reconciliation",
                    confirmed_by_resident_id,
                    now_iso,
                    now_iso,
                    now_iso,
                ),
            )

    conn.execute(
        """
        UPDATE bank_transactions
           SET visibility_scope = 'SHARED_HOUSE',
               reconciliation_status = 'CONFIRMED',
               promoted_by_resident_id = COALESCE(promoted_by_resident_id, ?),
               promoted_at = COALESCE(promoted_at, ?),
               updated_at = ?
         WHERE event_id = ?;
        """,
        (confirmed_by_resident_id, now_iso, now_iso, transaction_event_id),
    )

    if audit is not None:
        with contextlib.suppress(Exception):
            audit.log_event(
                conn,
                actor_ha_user_id=actor_user_id,
                actor_resident_id=confirmed_by_resident_id,
                actor_display_name=actor_user_id,
                auth_channel=auth_channel,
                action="bank.reconciliation_confirmed",
                entity_type="bank_transaction",
                entity_id=transaction_event_id,
                diff={
                    "journal_entry_id": je_id,
                    "link_type": link_type,
                    "bill_ids": settled_bill_ids,
                    "bill_split_ids": settled_charge_ids,
                    "amount_cents": amount_cents,
                },
                in_existing_transaction=True,
            )

    if not ha_event_emitted_by_ledger:
        new_balance = _get_resident_operational_balance(conn, resident_id) if resident_id else 0
        _fire_ha_event(
            registry,
            "sharehouse_payment_confirmed",
            {
                "transaction_event_id": transaction_event_id,
                "journal_entry_id": je_id,
                "reconciliation_type": link_type.lower(),
                "resident_id": resident_id,
                "bill_id": settled_bill_ids[0] if settled_bill_ids else None,
                "settled_bill_ids": settled_bill_ids,
                "settled_charge_ids": settled_charge_ids,
                "amount_cents": amount_cents,
                "overpayment_credit_cents": overpayment_credit_cents,
                "currency": currency,
                "confirmed_by_user_id": actor_user_id,
                "new_balance_cents": new_balance,
                "payment_rail": str(tx["payment_rail"]),
                "settled_at": str(tx["settled_at"] or tx["occurred_at"]),
            },
        )

    return _fetch_journal_entry_dict(conn, je_id)


def _fetch_journal_entry_dict(conn: sqlite3.Connection, je_id: str) -> dict[str, Any]:
    je = conn.execute("SELECT * FROM journal_entries WHERE id = ?;", (je_id,)).fetchone()
    if je is None:
        raise KeyError(f"JournalEntry {je_id!r} not found")
    lines = conn.execute(
        "SELECT * FROM ledger_lines WHERE journal_entry_id = ? ORDER BY id ASC;", (je_id,)
    ).fetchall()
    return {
        "id": str(je["id"]),
        "entry_number": int(je["entry_number"]),
        "entry_type": str(je["entry_type"]),
        "is_posted": bool(int(je["is_posted"])),
        "reverses_entry_id": je["reverses_entry_id"],
        "bill_id": je["bill_id"],
        "bank_tx_event_id": je["bank_tx_event_id"],
        "currency": str(je["currency"]),
        "effective_date": str(je["effective_date"]),
        "posted_at_utc": str(je["posted_at_utc"]),
        "created_by_ha_user_id": str(je["created_by_ha_user_id"]),
        "memo": str(je["memo"]),
        "lines": [
            {
                "id": str(ln["id"]),
                "account_code": str(ln["account_code"]),
                "resident_id": ln["resident_id"],
                "vendor_id": ln["vendor_id"],
                "bank_account_id": ln["bank_account_id"],
                "debit_cents": int(ln["debit_cents"]),
                "credit_cents": int(ln["credit_cents"]),
                "cent_debt_delta_micro_units": int(ln["cent_debt_delta_micro_units"]),
                "memo": ln["memo"],
            }
            for ln in lines
        ],
    }


def reconcile_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    registry: ServiceRegistry | None = None,
    audit: AuditLogger | None = None,
    actor_resident_id: str | None = None,
) -> dict[str, Any]:
    """Attempt automatic or HITL reconciliation for a single BankTransactionEvent."""
    tx = conn.execute(
        """
        SELECT bt.*, ba.account_mode, bc.house_id, bc.connection_owner_id
        FROM bank_transactions bt
        JOIN bank_accounts ba ON ba.id = bt.account_id
        JOIN bank_connections bc ON bc.id = ba.bank_connection_id
        WHERE bt.event_id = ?;
        """,
        (event_id,),
    ).fetchone()
    if tx is None:
        return {"status": "not_found"}

    trust = str(tx["trust_level"])
    if trust == "unverified_quarantine" or str(tx["status"]) == "DELETED":
        return {"status": "ignored", "reason": "unverified_or_deleted"}

    if str(tx["reconciliation_status"]) in {"CONFIRMED", "DISMISSED_PRIVATE", "SUPERSEDED_NOOP"}:
        return {"status": "already_finalized"}

    house_id = str(tx["house_id"])
    direction = str(tx["direction"])
    amount_cents = int(tx["amount_cents"])
    currency = str(tx["currency"])
    now_iso = _utc_now_iso()
    owner_id = actor_resident_id or str(tx["connection_owner_id"])
    is_authoritative = (
        trust in {"authoritative_api", "authoritative_file"} and str(tx["status"]) == "SETTLED"
    )

    if direction == "credit":
        res_id, attr_conf, attr_reason = attribute_resident_sender(
            conn,
            payid_hint=tx["payid_hint"],
            counterparty_name=tx["counterparty_name"],
        )
        if res_id is None:
            return {"status": "unmatched", "reason": attr_reason}

        memo_text = str(tx["osko_reference"] or tx["description"] or "")
        parsed_memo = parse_npp_memo(memo_text)

        split_rows = conn.execute(
            """
            SELECT bs.id AS split_id, bs.bill_id, bs.share_cents - bs.paid_cents AS remaining_cents,
                   b.category, COALESCE(bs.due_date, b.due_date, b.issue_date) AS eff_due_date
            FROM bill_splits bs
            JOIN bills b ON b.id = bs.bill_id
            WHERE bs.resident_id = ?
              AND bs.target_type = 'RESIDENT'
              AND bs.status IN ('OPEN', 'PARTIALLY_PAID')
              AND b.status IN ('APPROVED', 'PARTIALLY_PAID')
              AND b.currency = ?
              AND (bs.share_cents - bs.paid_cents) > 0;
            """,
            (res_id, currency),
        ).fetchall()

        open_charges = [
            OpenCharge(
                charge_id=str(sr["split_id"]),
                category=str(sr["category"]),
                due_date=date.fromisoformat(str(sr["eff_due_date"])),
                remaining_cents=int(sr["remaining_cents"]),
                bill_id=str(sr["bill_id"]),
            )
            for sr in split_rows
        ]
        hs_row = conn.execute(
            "SELECT max_overpayment_cents FROM house_settings WHERE house_id = ?;", (house_id,)
        ).fetchone()
        max_overpay = int(hs_row["max_overpayment_cents"]) if hs_row is not None else 500

        res = match_lump_sum(
            amount_cents,
            open_charges,
            memo_categories=parsed_memo.categories,
            max_overpayment_cents=max_overpay,
        )
        outcome = str(res["outcome"])
        matched_charges: list[OpenCharge] = res["charges"]
        overpay_cents = int(res["overpayment_credit_cents"])

        if (
            is_authoritative
            and attr_conf >= 0.95
            and outcome in {"AUTO_MATCH_EXACT", "AUTO_MATCH_OVERPAYMENT"}
        ):
            link_type = "LUMP_SUM_SPLIT" if len(matched_charges) > 1 else "RESIDENT_INFLOW"
            confirm_reconciliation(
                conn,
                transaction_event_id=event_id,
                link_type=link_type,
                bill_ids=[c.bill_id for c in matched_charges],
                bill_split_ids=[c.charge_id for c in matched_charges],
                resident_id=res_id,
                overpayment_credit_cents=overpay_cents,
                confirmed_by_resident_id=owner_id,
                actor_user_id="system:bank_reconciler",
                auth_channel="system_scheduler",
                registry=registry,
                audit=audit,
            )
            return {"status": "confirmed", "outcome": outcome}

        # Tentative or HITL route
        cand_bills = (
            list({c.bill_id for c in matched_charges})
            if matched_charges
            else [c.bill_id for c in open_charges[:5]]
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO reconciliation_links (
                id, bank_tx_event_id, link_type, bill_id, resident_id,
                matched_amount_cents, match_confidence, match_status,
                match_reason, created_at, updated_at
            ) VALUES (?, ?, 'RESIDENT_INFLOW', ?, ?, ?, ?, 'PROPOSED_HITL', ?, ?, ?);
            """,
            (
                f"rl_{uuid.uuid4().hex}",
                event_id,
                cand_bills[0] if cand_bills else None,
                res_id,
                amount_cents,
                attr_conf,
                f"{outcome}:{attr_reason}",
                now_iso,
                now_iso,
            ),
        )
        new_recon_status = (
            "TENTATIVE_MATCH"
            if (not is_authoritative and outcome in {"AUTO_MATCH_EXACT", "AUTO_MATCH_OVERPAYMENT"})
            else "MATCHED_HITL"
        )
        conn.execute(
            "UPDATE bank_transactions SET reconciliation_status = ?, updated_at = ? WHERE event_id = ?;",
            (new_recon_status, now_iso, event_id),
        )
        # NEVER emit sharehouse_payment_matched for PRIVATE_QUARANTINE transactions
        if str(tx["visibility_scope"]) == "SHARED_HOUSE":
            _fire_ha_event(
                registry,
                "sharehouse_payment_matched",
                {
                    "transaction_event_id": event_id,
                    "source_adapter": str(tx["source_adapter"]),
                    "trust_level": trust,
                    "amount_cents": amount_cents,
                    "currency": currency,
                    "matched_entity_type": "resident_charge",
                    "matched_entity_id": cand_bills[0] if cand_bills else res_id,
                    "confidence": attr_conf,
                    "resident_id": res_id,
                    "bill_ids": cand_bills,
                    "payment_rail": str(tx["payment_rail"]),
                    "requires_hitl": new_recon_status == "MATCHED_HITL",
                    "occurred_at": str(tx["occurred_at"]),
                },
            )
        return {"status": new_recon_status.lower(), "outcome": outcome}

    # Outgoing debit matching: BPAY, Non-BPAY (BSB/PayID), PayTo, BECS + Arrears
    return _reconcile_outgoing_debit(
        conn,
        tx=tx,
        is_authoritative=is_authoritative,
        owner_id=owner_id,
        registry=registry,
        audit=audit,
    )


def _reconcile_outgoing_debit(
    conn: sqlite3.Connection,
    *,
    tx: sqlite3.Row,
    is_authoritative: bool,
    owner_id: str,
    registry: ServiceRegistry | None,
    audit: AuditLogger | None,
) -> dict[str, Any]:
    event_id = str(tx["event_id"])
    amount_cents = int(tx["amount_cents"])
    currency = str(tx["currency"])
    tx_date = date.fromisoformat(str(tx["occurred_at"])[:10])
    biller_code = tx["bpay_biller_code"]
    bpay_crn = tx["bpay_crn"]
    rail = str(tx["payment_rail"])
    desc_cf = str(tx["description"] or "").casefold()
    cp_cf = str(tx["counterparty_name"] or "").casefold()
    now_iso = _utc_now_iso()

    open_bills = conn.execute(
        """
        SELECT b.*, vp.bank_biller_aliases_json
        FROM bills b
        LEFT JOIN vendor_profiles vp ON vp.id = b.vendor_id
        WHERE b.currency = ?
          AND b.status IN ('APPROVED', 'PARTIALLY_PAID')
          AND b.is_credit_note = 0;
        """,
        (currency,),
    ).fetchall()

    matched_bills: list[tuple[sqlite3.Row, float, str, list[str]]] = []

    for b in open_bills:
        issue_d = date.fromisoformat(str(b["issue_date"]))
        due_d = date.fromisoformat(str(b["due_date"] or b["issue_date"]))
        new_net = int(b["new_charges_cents"]) + int(b["adjustments_credits_cents"])
        total_due = int(b["total_amount_due_cents"])
        prev_bal = int(b["previous_balance_cents"])
        vendor_id = b["vendor_id"]

        # 1. BPAY match
        if biller_code and b["bpay_biller_code"] and str(b["bpay_biller_code"]) == str(biller_code):
            if tx_date < issue_d or tx_date > due_d + timedelta(days=30):
                continue
            crn_type = b["bpay_crn_type"]
            bill_crn = b["bpay_crn"]
            if crn_type == "variable" and bpay_crn and bill_crn and str(bpay_crn) != str(bill_crn):
                continue
            if bpay_crn and bill_crn and str(bpay_crn) != str(bill_crn):
                continue

            # Check arrears Case A / B / C
            if prev_bal > 0 and amount_cents == total_due and vendor_id:
                prior_unpaid = conn.execute(
                    """
                    SELECT id FROM bills
                    WHERE vendor_id = ? AND id != ? AND status IN ('APPROVED', 'PARTIALLY_PAID')
                      AND issue_date < ?
                    ORDER BY issue_date DESC LIMIT 1;
                    """,
                    (vendor_id, str(b["id"]), str(b["issue_date"])),
                ).fetchone()
                if prior_unpaid is not None:
                    matched_bills.append(
                        (b, 0.99, "bpay_arrears_case_b", [str(b["id"]), str(prior_unpaid["id"])])
                    )
                else:
                    # Case C: prior bill already PAID -> double payment risk -> HITL ONLY
                    matched_bills.append(
                        (b, 0.70, "POTENTIAL_DOUBLE_PAYMENT_ARREARS", [str(b["id"])])
                    )
                continue

            if amount_cents in (new_net, total_due):
                conf = 1.0 if (bpay_crn and bill_crn and str(bpay_crn) == str(bill_crn)) else 0.92
                matched_bills.append((b, conf, "bpay_exact", [str(b["id"])]))
            else:
                # Amount delta -> HITL only
                matched_bills.append((b, 0.75, "bpay_amount_delta", [str(b["id"])]))
            continue

        # 2. PayTo / BECS / Non-BPAY transfer
        aliases: list[str] = [str(b["vendor_name"])]
        if b["bank_biller_aliases_json"]:
            parsed = json.loads(str(b["bank_biller_aliases_json"]))
            if isinstance(parsed, list):
                aliases.extend(str(a) for a in parsed if a)
        alias_hit = any(a.casefold() in desc_cf or a.casefold() in cp_cf for a in aliases if a)

        payid_hit = bool(
            b["payid_value"]
            and (
                (
                    tx["payid_hint"]
                    and str(tx["payid_hint"]).casefold() == str(b["payid_value"]).casefold()
                )
                or str(b["payid_value"]).casefold() in desc_cf
            )
        )
        acct_hit = bool(b["account_number"] and str(b["account_number"]) in desc_cf)

        if not (alias_hit or payid_hit or acct_hit):
            continue

        if rail == "payto":
            if not (due_d - timedelta(days=3) <= tx_date <= due_d + timedelta(days=3)):
                continue
        elif rail == "becs_direct_debit":
            if tx_date < issue_d or tx_date > _add_au_business_days(due_d, 5):
                continue
        else:
            if tx_date < issue_d or tx_date > due_d + timedelta(days=14):
                continue

        if amount_cents in (new_net, total_due):
            if prev_bal > 0 and amount_cents == total_due and vendor_id:
                prior_unpaid = conn.execute(
                    """
                    SELECT id FROM bills
                    WHERE vendor_id = ? AND id != ? AND status IN ('APPROVED', 'PARTIALLY_PAID')
                      AND issue_date < ?
                    ORDER BY issue_date DESC LIMIT 1;
                    """,
                    (vendor_id, str(b["id"]), str(b["issue_date"])),
                ).fetchone()
                if prior_unpaid is not None:
                    matched_bills.append(
                        (b, 0.96, "vendor_arrears_case_b", [str(b["id"]), str(prior_unpaid["id"])])
                    )
                else:
                    matched_bills.append(
                        (b, 0.70, "POTENTIAL_DOUBLE_PAYMENT_ARREARS", [str(b["id"])])
                    )
            else:
                matched_bills.append((b, 0.95, f"{rail}_alias_exact", [str(b["id"])]))

    if not matched_bills:
        return {"status": "unmatched", "reason": "no_bill_match"}

    if len(matched_bills) == 1:
        bill_row, conf, reason, bill_ids = matched_bills[0]
        if (
            is_authoritative
            and conf >= 0.90
            and reason not in {"POTENTIAL_DOUBLE_PAYMENT_ARREARS", "bpay_amount_delta"}
        ):
            pay_method = str(bill_row["payment_method"])
            is_personal_autopay = (
                pay_method in {"autopay", "direct_debit", "payto"}
                and bill_row["paid_by_resident_id"] is not None
                and str(tx["account_mode"]) == "MIXED_PERSONAL"
            )
            link_type = "AUTOPAY_REIMBURSEMENT" if is_personal_autopay else "BILL_SETTLEMENT"
            confirm_reconciliation(
                conn,
                transaction_event_id=event_id,
                link_type=link_type,
                bill_ids=bill_ids,
                resident_id=str(bill_row["paid_by_resident_id"]) if is_personal_autopay else None,
                confirmed_by_resident_id=owner_id,
                actor_user_id="system:bank_reconciler",
                auth_channel="system_scheduler",
                registry=registry,
                audit=audit,
            )
            return {"status": "confirmed", "reason": reason, "bill_ids": bill_ids}

        conn.execute(
            """
            INSERT OR IGNORE INTO reconciliation_links (
                id, bank_tx_event_id, link_type, bill_id, resident_id,
                matched_amount_cents, match_confidence, match_status,
                match_reason, created_at, updated_at
            ) VALUES (?, ?, 'BILL_SETTLEMENT', ?, NULL, ?, ?, 'PROPOSED_HITL', ?, ?, ?);
            """,
            (
                f"rl_{uuid.uuid4().hex}",
                event_id,
                str(bill_row["id"]),
                amount_cents,
                conf,
                reason,
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            "UPDATE bank_transactions SET reconciliation_status = 'MATCHED_HITL', updated_at = ? WHERE event_id = ?;",
            (now_iso, event_id),
        )
        return {"status": "matched_hitl", "reason": reason, "bill_ids": bill_ids}

    # Multiple candidates -> HITL
    for bill_row, conf, reason, _ in matched_bills:
        conn.execute(
            """
            INSERT OR IGNORE INTO reconciliation_links (
                id, bank_tx_event_id, link_type, bill_id, resident_id,
                matched_amount_cents, match_confidence, match_status,
                match_reason, created_at, updated_at
            ) VALUES (?, ?, 'BILL_SETTLEMENT', ?, NULL, ?, ?, 'PROPOSED_HITL', ?, ?, ?);
            """,
            (
                f"rl_{uuid.uuid4().hex}",
                event_id,
                str(bill_row["id"]),
                amount_cents,
                conf,
                f"ambiguous:{reason}",
                now_iso,
                now_iso,
            ),
        )
    conn.execute(
        "UPDATE bank_transactions SET reconciliation_status = 'MATCHED_HITL', updated_at = ? WHERE event_id = ?;",
        (now_iso, event_id),
    )
    return {"status": "matched_hitl", "reason": "multiple_bill_candidates"}
