"""Debt simplification engine: house_pool, exact-pair + greedy max-heap, and <=12 bitmask DP."""

from __future__ import annotations

import heapq
import sqlite3
from dataclasses import dataclass
from typing import Literal

from sharehouse.schemas.common import SettlementMode

SimplificationAlgorithm = Literal["greedy_max_heap", "exact_dp"]


@dataclass(frozen=True)
class SimplifiedTransfer:
    from_resident_id: str
    to_target_type: Literal["HOUSE_POOL", "RESIDENT"]
    to_target_id: str
    amount_cents: int
    recommended_osko_memo: str


def _make_osko_memo(from_resident_id: str, to_target_id: str) -> str:
    tag = from_resident_id.upper().replace("RES_", "")[:8]
    if to_target_id == "HOUSE_POOL":
        return f"SH-POOL-{tag}"
    tgt = to_target_id.upper().replace("RES_", "")[:8]
    return f"SH-P2P-{tag}-{tgt}"


def _greedy_p2p(
    debtors: dict[str, int],
    creditors: dict[str, int],
) -> list[SimplifiedTransfer]:
    transfers: list[SimplifiedTransfer] = []

    # 1. Exact-pair pre-pass: b_i == -b_j (resident_id ASC tie-break)
    rem_debtors = dict(debtors)
    rem_creditors = dict(creditors)
    for d_id in sorted(list(rem_debtors.keys())):
        d_amt = rem_debtors.get(d_id, 0)
        if d_amt <= 0:
            continue
        matching_c = [c_id for c_id in sorted(rem_creditors.keys()) if rem_creditors[c_id] == d_amt]
        if matching_c:
            c_id = matching_c[0]
            transfers.append(
                SimplifiedTransfer(
                    from_resident_id=d_id,
                    to_target_type="RESIDENT",
                    to_target_id=c_id,
                    amount_cents=d_amt,
                    recommended_osko_memo=_make_osko_memo(d_id, c_id),
                )
            )
            del rem_debtors[d_id]
            del rem_creditors[c_id]

    # 2. Greedy Max-Heap keyed by (-magnitude, resident_id ASC)
    d_heap: list[tuple[int, str]] = [(-amt, rid) for rid, amt in rem_debtors.items() if amt > 0]
    c_heap: list[tuple[int, str]] = [(-amt, rid) for rid, amt in rem_creditors.items() if amt > 0]
    heapq.heapify(d_heap)
    heapq.heapify(c_heap)

    while d_heap and c_heap:
        neg_d, d_id = heapq.heappop(d_heap)
        neg_c, c_id = heapq.heappop(c_heap)
        d_amt = -neg_d
        c_amt = -neg_c
        amt = min(d_amt, c_amt)
        transfers.append(
            SimplifiedTransfer(
                from_resident_id=d_id,
                to_target_type="RESIDENT",
                to_target_id=c_id,
                amount_cents=amt,
                recommended_osko_memo=_make_osko_memo(d_id, c_id),
            )
        )
        if d_amt > amt:
            heapq.heappush(d_heap, (-(d_amt - amt), d_id))
        if c_amt > amt:
            heapq.heappush(c_heap, (-(c_amt - amt), c_id))

    return transfers


def _exact_dp_p2p(balances: dict[str, int]) -> list[SimplifiedTransfer]:
    """Exact bitmask DP partitioning non-zero balances into maximum zero-sum subsets (n <= 12)."""
    items = sorted((rid, amt) for rid, amt in balances.items() if amt != 0)
    n = len(items)
    if n <= 1:
        return []
    if n > 12 or sum(amt for _, amt in items) != 0:
        debtors = {rid: amt for rid, amt in items if amt > 0}
        creditors = {rid: -amt for rid, amt in items if amt < 0}
        return _greedy_p2p(debtors, creditors)

    full_mask = (1 << n) - 1
    subset_sum = [0] * (1 << n)
    for mask in range(1, 1 << n):
        lsb = mask & -mask
        idx = lsb.bit_length() - 1
        subset_sum[mask] = subset_sum[mask ^ lsb] + items[idx][1]

    # dp[mask] = max number of disjoint zero-sum non-empty subsets partitioning `mask`
    # For each mask with subset_sum[mask] == 0, dp[mask] >= 1.
    dp = [-1] * (1 << n)
    choice = [0] * (1 << n)
    dp[0] = 0

    zero_masks = [m for m in range(1, 1 << n) if subset_sum[m] == 0]
    for mask in zero_masks:
        best_parts = 1
        best_sub = mask
        # Iterate proper non-empty zero-sum submasks
        sub = (mask - 1) & mask
        while sub > 0:
            if subset_sum[sub] == 0 and dp[mask ^ sub] >= 0:
                cand = 1 + dp[mask ^ sub]
                if cand > best_parts:
                    best_parts = cand
                    best_sub = sub
            sub = (sub - 1) & mask
        dp[mask] = best_parts
        choice[mask] = best_sub

    # Reconstruct disjoint zero-sum subsets
    groups: list[list[tuple[str, int]]] = []
    cur = full_mask
    while cur > 0:
        sub = choice[cur] if choice[cur] > 0 else cur
        groups.append([items[i] for i in range(n) if (sub >> i) & 1])
        cur ^= sub

    transfers: list[SimplifiedTransfer] = []
    for grp in groups:
        debtors = {rid: amt for rid, amt in grp if amt > 0}
        creditors = {rid: -amt for rid, amt in grp if amt < 0}
        transfers.extend(_greedy_p2p(debtors, creditors))
    return transfers


def simplify_debts(
    balances_by_resident: dict[str, int],
    *,
    mode: SettlementMode = "peer_to_peer",
    algorithm: SimplificationAlgorithm = "greedy_max_heap",
) -> list[SimplifiedTransfer]:
    """Compute minimal settlement transfers from operational 1100 balances.

    Positive balance = resident owes house/peers; negative balance = house/peers owe resident.
    """
    non_zero = {rid: amt for rid, amt in balances_by_resident.items() if amt != 0}
    if not non_zero:
        return []

    if mode == "house_pool":
        transfers: list[SimplifiedTransfer] = []
        for rid in sorted(non_zero.keys()):
            amt = non_zero[rid]
            if amt > 0:
                transfers.append(
                    SimplifiedTransfer(
                        from_resident_id=rid,
                        to_target_type="HOUSE_POOL",
                        to_target_id="HOUSE_POOL",
                        amount_cents=amt,
                        recommended_osko_memo=_make_osko_memo(rid, "HOUSE_POOL"),
                    )
                )
        return transfers

    # peer_to_peer mode
    if algorithm == "exact_dp" and len(non_zero) <= 12 and sum(non_zero.values()) == 0:
        return _exact_dp_p2p(non_zero)

    debtors = {rid: amt for rid, amt in non_zero.items() if amt > 0}
    creditors = {rid: -amt for rid, amt in non_zero.items() if amt < 0}
    return _greedy_p2p(debtors, creditors)


def compute_operational_balances_for_simplification(
    conn: sqlite3.Connection,
    house_id: str = "default",
) -> dict[str, int]:
    """Read 1100 operational balances excluding ring-fenced bonds/prepaid/holdback and DISPUTED shares."""
    bal_rows = conn.execute(
        """
        SELECT ll.resident_id,
               COALESCE(SUM(ll.debit_cents), 0) - COALESCE(SUM(ll.credit_cents), 0) AS bal
        FROM ledger_lines ll
        JOIN journal_entries je ON je.id = ll.journal_entry_id
        WHERE je.house_id = ? AND je.is_posted = 1
          AND ll.account_code = '1100' AND ll.resident_id IS NOT NULL
        GROUP BY ll.resident_id;
        """,
        (house_id,),
    ).fetchall()
    balances = {str(r["resident_id"]): int(r["bal"]) for r in bal_rows}

    # Subtract unpaid portion of DISPUTED bill_splits so disputed items are frozen from nags
    disputed_rows = conn.execute(
        """
        SELECT bs.resident_id,
               COALESCE(SUM(MAX(0, bs.share_cents - bs.paid_cents)), 0) AS disputed_open
        FROM bill_splits bs
        JOIN bills b ON b.id = bs.bill_id
        WHERE b.house_id = ?
          AND bs.target_type = 'RESIDENT'
          AND bs.resident_id IS NOT NULL
          AND (b.status = 'DISPUTED' OR bs.status = 'DISPUTED')
        GROUP BY bs.resident_id;
        """,
        (house_id,),
    ).fetchall()
    for dr in disputed_rows:
        rid = str(dr["resident_id"])
        if rid in balances:
            balances[rid] -= int(dr["disputed_open"])

    return balances
