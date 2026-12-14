"""Flexible 7-strategy splitting engine composing occupancy proration and Hamilton rounding."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta
from fractions import Fraction
from typing import Any, Literal

from sharehouse.ledger.fx import convert_to_base_cents
from sharehouse.ledger.hamilton import (
    fraction_weights_to_int_weights,
    hamilton_allocate,
)
from sharehouse.ledger.proration import (
    OccupancySpec,
    RoomSpec,
    TotalVacancyFallback,
    compute_day_by_day_proration,
)
from sharehouse.schemas.common import SplitStrategy, VacancyPolicy

LateFeePolicy = Literal[
    "shared_equal", "proportional_to_delinquent_arrears", "custom_hitl_override"
]


class SplitValidationError(ValueError):
    """Raised when split inputs violate mathematical or policy invariants."""


@dataclass(frozen=True)
class ComputedShare:
    target_type: Literal["RESIDENT", "HOUSE_FUND", "LANDLORD"]
    resident_id: str | None
    occupied_days: int
    total_period_days: int
    weight_numerator: int
    weight_denominator: int
    supply_share_cents: int
    usage_share_cents: int
    share_cents: int
    cent_debt_delta_micro_units: int


@dataclass(frozen=True)
class ComputedLineAllocation:
    line_index: int
    bill_line_item_id: int | None
    resident_id: str
    share_cents: int
    tax_share_cents: int


@dataclass(frozen=True)
class SplitCalculationResult:
    bill_id: str
    currency: str
    base_currency: str
    splittable_principal_cents: int
    base_splittable_principal_cents: int
    personal_excluded_cents: int
    vacancy_absorbed_cents: int
    late_fee_cents: int
    shares: tuple[ComputedShare, ...]
    line_allocations: tuple[ComputedLineAllocation, ...] = field(default_factory=tuple)
    flags: tuple[str, ...] = field(default_factory=tuple)


def load_house_proration_inputs(
    conn: sqlite3.Connection,
    house_id: str,
    *,
    period_start: str | None,
    period_end: str | None,
    participant_resident_ids: list[str] | None = None,
    exclude_away_in_range: bool = False,
) -> tuple[list[RoomSpec], list[OccupancySpec], str]:
    """Load rooms, non-guest occupancies, and total_vacancy_fallback from DB."""
    hs_row = conn.execute(
        "SELECT total_vacancy_fallback FROM house_settings WHERE house_id = ?;",
        (house_id,),
    ).fetchone()
    fallback: str = str(hs_row["total_vacancy_fallback"]) if hs_row else "charge_house_fund"

    room_rows = conn.execute(
        "SELECT id, weight_milli, is_active FROM rooms WHERE house_id = ? ORDER BY id ASC;",
        (house_id,),
    ).fetchall()
    rooms = [
        RoomSpec(
            room_id=str(r["id"]),
            weight_milli=int(r["weight_milli"]),
            is_active=bool(int(r["is_active"])),
        )
        for r in room_rows
    ]

    if participant_resident_ids is not None:
        allowed_set = set(participant_resident_ids)
        res_rows = conn.execute(
            """
            SELECT r.id, r.role, r.away_mode_active, r.away_from, r.away_until,
                   rps.presence_away_opt_in, rps.presence_status, rps.away_since_date
            FROM residents r
            LEFT JOIN resident_privacy_settings rps ON rps.resident_id = r.id
            WHERE r.house_id = ?
            ORDER BY r.id ASC;
            """,
            (house_id,),
        ).fetchall()
        res_rows = [r for r in res_rows if str(r["id"]) in allowed_set]
    else:
        res_rows = conn.execute(
            """
            SELECT r.id, r.role, r.away_mode_active, r.away_from, r.away_until,
                   rps.presence_away_opt_in, rps.presence_status, rps.away_since_date
            FROM residents r
            LEFT JOIN resident_privacy_settings rps ON rps.resident_id = r.id
            WHERE r.house_id = ? AND r.role != 'guest'
            ORDER BY r.id ASC;
            """,
            (house_id,),
        ).fetchall()

    res_ids = [str(r["id"]) for r in res_rows]
    if not res_ids:
        return rooms, [], fallback

    placeholders = ",".join("?" for _ in res_ids)
    occ_rows = conn.execute(
        f"""
        SELECT resident_id, room_id, move_in_date, move_out_date, rent_weight_override_milli
        FROM occupancies
        WHERE house_id = ? AND resident_id IN ({placeholders})
        ORDER BY move_in_date ASC, resident_id ASC;
        """,
        (house_id, *res_ids),
    ).fetchall()

    away_map: dict[str, tuple[date | None, date | None]] = {}
    if exclude_away_in_range:
        for r in res_rows:
            rid = str(r["id"])
            if int(r["away_mode_active"] or 0) == 1 and r["away_from"]:
                af = date.fromisoformat(str(r["away_from"]))
                au = date.fromisoformat(str(r["away_until"])) if r["away_until"] else None
                away_map[rid] = (af, au)
            elif (
                int(r["presence_away_opt_in"] or 0) == 1
                and r["presence_status"] == "AWAY"
                and r["away_since_date"]
            ):
                af = date.fromisoformat(str(r["away_since_date"]))
                away_map[rid] = (af, None)

    occupancies: list[OccupancySpec] = []
    seen_res_with_occ: set[str] = set()
    for row in occ_rows:
        rid = str(row["resident_id"])
        seen_res_with_occ.add(rid)
        m_in = date.fromisoformat(str(row["move_in_date"]))
        m_out = date.fromisoformat(str(row["move_out_date"])) if row["move_out_date"] else None
        if rid in away_map:
            af_opt, au_opt = away_map[rid]
            if af_opt is not None:
                # Split occupancy around away interval if away overlaps
                if af_opt > m_in:
                    pre_end = (
                        min(m_out, af_opt - timedelta(days=1))
                        if m_out
                        else af_opt - timedelta(days=1)
                    )
                    if pre_end >= m_in:
                        occupancies.append(
                            OccupancySpec(
                                resident_id=rid,
                                room_id=str(row["room_id"]),
                                move_in_date=m_in,
                                move_out_date=pre_end,
                                weight_override_milli=row["rent_weight_override_milli"],
                            )
                        )
                if au_opt is not None and (m_out is None or au_opt < m_out):
                    post_start = max(m_in, au_opt + timedelta(days=1))
                    if m_out is None or post_start <= m_out:
                        occupancies.append(
                            OccupancySpec(
                                resident_id=rid,
                                room_id=str(row["room_id"]),
                                move_in_date=post_start,
                                move_out_date=m_out,
                                weight_override_milli=row["rent_weight_override_milli"],
                            )
                        )
                continue
        occupancies.append(
            OccupancySpec(
                resident_id=rid,
                room_id=str(row["room_id"]),
                move_in_date=m_in,
                move_out_date=m_out,
                weight_override_milli=row["rent_weight_override_milli"],
            )
        )

    # If a selected resident has no occupancy row (e.g. bootstrap admin without room yet),
    # fall back to active resident list when explicit participants or no occupancies exist
    if not occupancies and (period_start or period_end or participant_resident_ids is not None):
        ref_start = date.fromisoformat(period_start or period_end or "2000-01-01")
        active_res = [r for r in res_rows if str(r["role"]) in {"admin", "member"}]
        default_room = rooms[0].room_id if rooms else "virtual_room"
        for r in active_res:
            rid = str(r["id"])
            if rid not in seen_res_with_occ:
                occupancies.append(
                    OccupancySpec(resident_id=rid, room_id=default_room, move_in_date=ref_start)
                )

    return rooms, occupancies, fallback


def load_cent_debts(
    conn: sqlite3.Connection,
    house_id: str,
    currency: str,
) -> dict[str, int]:
    """Load persisted cent_debt_micro_units per resident for (house_id, currency)."""
    rows = conn.execute(
        """
        SELECT resident_id, cent_debt_micro_units
        FROM resident_cent_debts
        WHERE house_id = ? AND currency = ?;
        """,
        (house_id, currency),
    ).fetchall()
    return {str(r["resident_id"]): int(r["cent_debt_micro_units"]) for r in rows}


def _target_fractions_to_shares(
    principal_cents: int,
    target_fractions: dict[str, Fraction],
    cent_debts: dict[str, int],
    *,
    occupied_days: dict[str, int],
    total_period_days: int,
    as_supply: bool = False,
    as_usage: bool = False,
) -> tuple[dict[str, int], dict[str, int], dict[str, tuple[int, int]]]:
    """Run Hamilton on exact Fraction weights, returning (shares_by_target, deltas_by_resident, weight_ratios)."""
    if not target_fractions:
        if principal_cents != 0:
            raise SplitValidationError("No eligible targets for non-zero principal")
        return {}, {}, {}

    int_weights = fraction_weights_to_int_weights(target_fractions)
    # Only resident targets participate in cent_debt tie-breaking (default 0 for HOUSE_FUND/LANDLORD)
    debt_map = {
        key: (
            cent_debts.get(key.removeprefix("RESIDENT:"), 0) if key.startswith("RESIDENT:") else 0
        )
        for key in int_weights
    }
    shares, deltas = hamilton_allocate(principal_cents, int_weights, debt_map)
    res_deltas = {
        key.removeprefix("RESIDENT:"): delta
        for key, delta in deltas.items()
        if key.startswith("RESIDENT:")
    }
    weight_ratios = {
        key: (frac.numerator, frac.denominator)
        for key, frac in target_fractions.items()
        if key in int_weights
    }
    return shares, res_deltas, weight_ratios


def _allocate_equal_or_room_weight(
    conn: sqlite3.Connection,
    *,
    house_id: str,
    principal_cents: int,
    period_start: str | None,
    period_end: str | None,
    vacancy_policy: VacancyPolicy,
    weight_mode: Literal["equal", "room_weight"],
    cent_debts: dict[str, int],
    participant_resident_ids: list[str] | None = None,
    exclude_away: bool = False,
    supply_cents: int | None = None,
    usage_cents: int | None = None,
) -> tuple[list[ComputedShare], list[str]]:
    rooms, occupancies, fallback_str = load_house_proration_inputs(
        conn,
        house_id,
        period_start=period_start,
        period_end=period_end,
        participant_resident_ids=participant_resident_ids,
        exclude_away_in_range=exclude_away,
    )
    fallback: TotalVacancyFallback = (
        "charge_landlord" if fallback_str == "charge_landlord" else "charge_house_fund"
    )

    flags: list[str] = []
    if period_start and period_end:
        proration = compute_day_by_day_proration(
            period_start=period_start,
            period_end=period_end,
            rooms=rooms,
            occupancies=occupancies,
            vacancy_policy=vacancy_policy,
            total_vacancy_fallback=fallback,
            weight_mode=weight_mode,
        )
        flags.extend(proration.flags)
        target_fracs = proration.target_fractions
        occ_days = proration.occupied_days_by_resident
        total_days = proration.total_period_days
    else:
        # Single-day snapshot on issue_date or active residents
        if not occupancies:
            res_rows = conn.execute(
                """
                SELECT id FROM residents
                WHERE house_id = ? AND is_active = 1 AND role IN ('admin', 'member')
                ORDER BY id ASC;
                """,
                (house_id,),
            ).fetchall()
            rids = participant_resident_ids or [str(r["id"]) for r in res_rows]
            if not rids:
                flags.append("TOTAL_PERIOD_VACANCY_NO_OCCUPANTS")
                target_key = "LANDLORD" if fallback == "charge_landlord" else "HOUSE_FUND"
                target_fracs = {target_key: Fraction(1)}
            else:
                target_fracs = {f"RESIDENT:{rid}": Fraction(1, len(rids)) for rid in sorted(rids)}
            occ_days = {rid: 1 for rid in (rids if rids else [])}
            total_days = 1
        else:
            # Compute weights from active occupancies
            by_room: dict[str, list[OccupancySpec]] = {}
            for occ in occupancies:
                if occ.move_out_date is None:
                    by_room.setdefault(occ.room_id, []).append(occ)
            if not by_room:
                by_room_all: dict[str, list[OccupancySpec]] = {}
                for occ in occupancies:
                    by_room_all.setdefault(occ.room_id, []).append(occ)
                by_room = by_room_all

            room_map = {r.room_id: r for r in rooms}
            if weight_mode == "equal":
                rids = sorted({occ.resident_id for occs in by_room.values() for occ in occs})
                target_fracs = {f"RESIDENT:{rid}": Fraction(1, len(rids)) for rid in rids}
                occ_days = {rid: 1 for rid in rids}
            else:
                raw_w: dict[str, Fraction] = {}
                for room_id, occs in by_room.items():
                    rm = room_map.get(room_id)
                    wm = rm.weight_milli if rm else 1000
                    k_m = len(occs)
                    for occ in occs:
                        eff = (
                            Fraction(occ.weight_override_milli, 1)
                            if occ.weight_override_milli is not None
                            else Fraction(wm, k_m)
                        )
                        raw_w[occ.resident_id] = raw_w.get(occ.resident_id, Fraction(0)) + eff
                total_w = sum(raw_w.values())
                if total_w > 0:
                    target_fracs = {f"RESIDENT:{rid}": w / total_w for rid, w in raw_w.items()}
                else:
                    n_res = max(1, len(raw_w))
                    target_fracs = {f"RESIDENT:{rid}": Fraction(1, n_res) for rid in raw_w}
                occ_days = {rid: 1 for rid in raw_w}
            total_days = 1

    shares_map, deltas_map, weight_ratios = _target_fractions_to_shares(
        principal_cents,
        target_fracs,
        cent_debts,
        occupied_days=occ_days,
        total_period_days=total_days,
    )

    computed: list[ComputedShare] = []
    for target_key in sorted(shares_map.keys()):
        amount = shares_map[target_key]
        wn, wd = weight_ratios.get(target_key, (1, 1))
        if target_key.startswith("RESIDENT:"):
            rid = target_key.removeprefix("RESIDENT:")
            t_type: Literal["RESIDENT", "HOUSE_FUND", "LANDLORD"] = "RESIDENT"
            delta = deltas_map.get(rid, 0)
            odays = occ_days.get(rid, 0)
        elif target_key == "HOUSE_FUND":
            rid = None
            t_type = "HOUSE_FUND"
            delta = 0
            odays = 0
        else:
            rid = None
            t_type = "LANDLORD"
            delta = 0
            odays = 0

        sup = amount if supply_cents is not None and usage_cents is None else 0
        usg = amount if usage_cents is not None and supply_cents is None else 0
        computed.append(
            ComputedShare(
                target_type=t_type,
                resident_id=rid,
                occupied_days=odays,
                total_period_days=total_days,
                weight_numerator=wn,
                weight_denominator=wd,
                supply_share_cents=sup,
                usage_share_cents=usg,
                share_cents=amount,
                cent_debt_delta_micro_units=delta,
            )
        )
    return computed, flags


def _merge_computed_shares(
    parts: list[list[ComputedShare]],
) -> list[ComputedShare]:
    """Merge multiple pass results (e.g. supply + usage, base + late fee, or line items) per target."""
    merged: dict[
        tuple[Literal["RESIDENT", "HOUSE_FUND", "LANDLORD"], str | None], dict[str, Any]
    ] = {}
    for share_list in parts:
        for s in share_list:
            key: tuple[Literal["RESIDENT", "HOUSE_FUND", "LANDLORD"], str | None] = (
                s.target_type,
                s.resident_id,
            )
            if key not in merged:
                merged[key] = {
                    "target_type": s.target_type,
                    "resident_id": s.resident_id,
                    "occupied_days": s.occupied_days,
                    "total_period_days": s.total_period_days,
                    "weight_numerator": s.weight_numerator,
                    "weight_denominator": s.weight_denominator,
                    "supply_share_cents": s.supply_share_cents,
                    "usage_share_cents": s.usage_share_cents,
                    "share_cents": s.share_cents,
                    "cent_debt_delta_micro_units": s.cent_debt_delta_micro_units,
                }
            else:
                entry = merged[key]
                entry["occupied_days"] = max(entry["occupied_days"], s.occupied_days)
                entry["total_period_days"] = max(entry["total_period_days"], s.total_period_days)
                entry["supply_share_cents"] += s.supply_share_cents
                entry["usage_share_cents"] += s.usage_share_cents
                entry["share_cents"] += s.share_cents
                entry["cent_debt_delta_micro_units"] += s.cent_debt_delta_micro_units

    result: list[ComputedShare] = []
    for key in sorted(merged.keys(), key=lambda x: (x[0], x[1] or "")):
        e = merged[key]
        result.append(
            ComputedShare(
                target_type=e["target_type"],
                resident_id=e["resident_id"],
                occupied_days=e["occupied_days"],
                total_period_days=e["total_period_days"],
                weight_numerator=e["weight_numerator"],
                weight_denominator=e["weight_denominator"],
                supply_share_cents=e["supply_share_cents"],
                usage_share_cents=e["usage_share_cents"],
                share_cents=e["share_cents"],
                cent_debt_delta_micro_units=e["cent_debt_delta_micro_units"],
            )
        )
    return result


def compute_bill_split(
    conn: sqlite3.Connection,
    *,
    bill_id: str,
    split_strategy: SplitStrategy,
    vacancy_policy: VacancyPolicy,
    late_fee_policy: LateFeePolicy = "shared_equal",
    use_submeter_kwh: bool = False,
    fixed_cents_by_resident: dict[str, int] | None = None,
    bps_by_resident: dict[str, int] | None = None,
    line_item_assignments: list[dict[str, Any]] | None = None,
    participant_resident_ids: list[str] | None = None,
    submeter_wh_by_resident: dict[str, int] | None = None,
    submeter_coverage_pct: float | None = None,
    submeter_max_gap_hours: float | None = None,
    supply_charge_cents_override: int | None = None,
    fx_numerator: int | None = None,
    fx_denominator: int | None = None,
    fx_fee_cents: int | None = None,
) -> SplitCalculationResult:
    """Compute exact integer splits for a bill across all 7 strategies without mutating cent_debts."""
    bill_row = conn.execute(
        """
        SELECT id, house_id, currency, base_currency, fx_numerator, fx_denominator, fx_fee_cents,
               period_start, period_end, new_charges_cents, adjustments_credits_cents,
               personal_excluded_cents, usage_quantity, usage_unit, extracted_payload_json
        FROM bills
        WHERE id = ?;
        """,
        (bill_id,),
    ).fetchone()
    if bill_row is None:
        raise ValueError(f"Bill {bill_id!r} not found")

    if bps_by_resident is not None:
        for rid, raw_bps in bps_by_resident.items():
            if isinstance(raw_bps, bool) or not isinstance(raw_bps, int):
                raise SplitValidationError(
                    f"bps_by_resident[{rid!r}] must be an integer in 0..10000, got {raw_bps!r}"
                )
            if raw_bps < 0 or raw_bps > 10000:
                raise SplitValidationError(
                    f"bps_by_resident[{rid!r}] must be between 0 and 10000, got {raw_bps}"
                )

    if fixed_cents_by_resident is not None:
        for rid, raw_fixed in fixed_cents_by_resident.items():
            if isinstance(raw_fixed, bool) or not isinstance(raw_fixed, int) or raw_fixed < 0:
                raise SplitValidationError(
                    f"fixed_cents_by_resident[{rid!r}] must be a non-negative integer, got {raw_fixed!r}"
                )

    house_id = str(bill_row["house_id"])
    currency = str(bill_row["currency"])
    base_currency = str(bill_row["base_currency"])
    eff_fx_num = fx_numerator if fx_numerator is not None else int(bill_row["fx_numerator"])
    eff_fx_den = fx_denominator if fx_denominator is not None else int(bill_row["fx_denominator"])
    eff_fx_fee = fx_fee_cents if fx_fee_cents is not None else int(bill_row["fx_fee_cents"])

    period_start: str | None = bill_row["period_start"]
    period_end: str | None = bill_row["period_end"]
    new_charges_cents = int(bill_row["new_charges_cents"])
    adjustments_credits_cents = int(bill_row["adjustments_credits_cents"])

    line_rows = conn.execute(
        """
        SELECT id, line_order, description, charge_type, amount_cents, gst_applicable,
               allocation_mode, assigned_resident_ids_json, split_rule_json
        FROM bill_line_items
        WHERE bill_id = ?
        ORDER BY line_order ASC, id ASC;
        """,
        (bill_id,),
    ).fetchall()

    # Apply line_item_assignments overrides in-memory for preview/approval calculation
    override_by_idx: dict[int, dict[str, Any]] = {}
    if line_item_assignments:
        for item in line_item_assignments:
            override_by_idx[int(item["line_index"])] = item

    effective_lines: list[dict[str, Any]] = []
    personal_excluded_cents = 0
    if line_rows:
        for idx, lr in enumerate(line_rows):
            ov = override_by_idx.get(idx) or override_by_idx.get(int(lr["line_order"]))
            alloc_mode = str(ov["allocation_mode"]) if ov else str(lr["allocation_mode"])
            assigned_ids: list[str] = (
                list(ov.get("assigned_resident_ids") or [])
                if ov and "assigned_resident_ids" in ov
                else list(json.loads(str(lr["assigned_resident_ids_json"])))
            )
            amt = int(lr["amount_cents"])
            if alloc_mode == "personal_excluded":
                personal_excluded_cents += max(0, amt)
            effective_lines.append(
                {
                    "id": int(lr["id"]),
                    "line_index": idx,
                    "description": str(lr["description"]),
                    "charge_type": str(lr["charge_type"]),
                    "amount_cents": amt,
                    "allocation_mode": alloc_mode,
                    "assigned_resident_ids": assigned_ids,
                    "split_strategy": (ov.get("split_strategy") if ov else None),
                }
            )
    else:
        personal_excluded_cents = int(bill_row["personal_excluded_cents"])

    splittable_principal_cents = (
        new_charges_cents + adjustments_credits_cents - personal_excluded_cents
    )
    base_principal_cents = convert_to_base_cents(
        splittable_principal_cents,
        fx_numerator=eff_fx_num,
        fx_denominator=eff_fx_den,
        fx_fee_cents=eff_fx_fee,
    )

    # Working copy of cent_debts in base_currency
    cent_debts = load_cent_debts(conn, house_id, base_currency)
    flags: list[str] = []
    line_allocations: list[ComputedLineAllocation] = []

    # Separate positive late fees (adjustments_credits_cents > 0) when not itemized_lines
    late_fee_cents = 0
    core_principal_cents = base_principal_cents
    if (
        adjustments_credits_cents > 0
        and split_strategy != "itemized_lines"
        and new_charges_cents - personal_excluded_cents >= 0
    ):
        late_fee_cents = convert_to_base_cents(
            adjustments_credits_cents,
            fx_numerator=eff_fx_num,
            fx_denominator=eff_fx_den,
            fx_fee_cents=0,
        )
        core_principal_cents = base_principal_cents - late_fee_cents

    shares_parts: list[list[ComputedShare]] = []

    if split_strategy in ("equal", "room_weight"):
        part, pflags = _allocate_equal_or_room_weight(
            conn,
            house_id=house_id,
            principal_cents=core_principal_cents,
            period_start=period_start,
            period_end=period_end,
            vacancy_policy=vacancy_policy,
            weight_mode=split_strategy,
            cent_debts=cent_debts,
            participant_resident_ids=participant_resident_ids,
        )
        shares_parts.append(part)
        flags.extend(pflags)

    elif split_strategy == "fixed_plus_remainder":
        fixed_map = {k: int(v) for k, v in (fixed_cents_by_resident or {}).items() if int(v) > 0}
        fixed_sum = sum(fixed_map.values())
        if core_principal_cents >= 0 and fixed_sum > core_principal_cents:
            raise SplitValidationError(
                f"SUM(fixed_cents)={fixed_sum} exceeds principal={core_principal_cents}"
            )
        remainder_cents = core_principal_cents - fixed_sum
        rem_part, pflags = _allocate_equal_or_room_weight(
            conn,
            house_id=house_id,
            principal_cents=remainder_cents,
            period_start=period_start,
            period_end=period_end,
            vacancy_policy=vacancy_policy,
            weight_mode="equal",
            cent_debts=cent_debts,
            participant_resident_ids=participant_resident_ids,
        )
        flags.extend(pflags)
        fixed_shares = [
            ComputedShare(
                target_type="RESIDENT",
                resident_id=rid,
                occupied_days=0,
                total_period_days=rem_part[0].total_period_days if rem_part else 1,
                weight_numerator=1,
                weight_denominator=1,
                supply_share_cents=0,
                usage_share_cents=0,
                share_cents=amt,
                cent_debt_delta_micro_units=0,
            )
            for rid, amt in sorted(fixed_map.items())
        ]
        shares_parts.extend([fixed_shares, rem_part])

    elif split_strategy == "percentage_bps":
        if not bps_by_resident:
            raise SplitValidationError("percentage_bps strategy requires bps_by_resident")
        clean_bps = {k: int(v) for k, v in bps_by_resident.items() if int(v) > 0}
        if sum(bps_by_resident.values()) != 10000:
            raise SplitValidationError(
                f"percentage_bps requires SUM(bps) == 10000, got {sum(bps_by_resident.values())}"
            )
        shares_map, deltas_map = hamilton_allocate(core_principal_cents, clean_bps, cent_debts)
        shares_parts.append(
            [
                ComputedShare(
                    target_type="RESIDENT",
                    resident_id=rid,
                    occupied_days=0,
                    total_period_days=1,
                    weight_numerator=clean_bps[rid],
                    weight_denominator=10000,
                    supply_share_cents=0,
                    usage_share_cents=0,
                    share_cents=shares_map[rid],
                    cent_debt_delta_micro_units=deltas_map[rid],
                )
                for rid in sorted(shares_map.keys())
            ]
        )

    elif split_strategy == "hybrid_supply_plus_usage":
        if supply_charge_cents_override is not None:
            raw_supply = supply_charge_cents_override
        else:
            raw_supply = sum(
                int(line["amount_cents"])
                for line in effective_lines
                if line["charge_type"] == "supply_charge"
                and line["allocation_mode"] != "personal_excluded"
            )
        supply_cents = convert_to_base_cents(
            raw_supply,
            fx_numerator=eff_fx_num,
            fx_denominator=eff_fx_den,
            fx_fee_cents=0,
        )
        if supply_cents > core_principal_cents and core_principal_cents >= 0:
            supply_cents = core_principal_cents
        usage_cents = core_principal_cents - supply_cents

        sup_part, sflags = _allocate_equal_or_room_weight(
            conn,
            house_id=house_id,
            principal_cents=supply_cents,
            period_start=period_start,
            period_end=period_end,
            vacancy_policy=vacancy_policy,
            weight_mode="equal",
            cent_debts=cent_debts,
            participant_resident_ids=participant_resident_ids,
            exclude_away=False,
            supply_cents=supply_cents,
        )
        flags.extend(sflags)
        # Update in-memory cent_debts between supply and usage passes so deltas stay fair
        working_debts = dict(cent_debts)
        for s in sup_part:
            if s.resident_id is not None:
                working_debts[s.resident_id] = (
                    working_debts.get(s.resident_id, 0) + s.cent_debt_delta_micro_units
                )

        if use_submeter_kwh and submeter_wh_by_resident is not None:
            usg_part, uflags = _allocate_submeter(
                conn,
                house_id=house_id,
                principal_cents=usage_cents,
                period_start=period_start,
                period_end=period_end,
                vacancy_policy=vacancy_policy,
                cent_debts=working_debts,
                bill_usage_qty=bill_row["usage_quantity"],
                bill_usage_unit=bill_row["usage_unit"],
                submeter_wh_by_resident=submeter_wh_by_resident,
                submeter_coverage_pct=submeter_coverage_pct,
                submeter_max_gap_hours=submeter_max_gap_hours,
                participant_resident_ids=participant_resident_ids,
                as_usage=True,
            )
            flags.extend(uflags)
        else:
            usg_part, uflags = _allocate_equal_or_room_weight(
                conn,
                house_id=house_id,
                principal_cents=usage_cents,
                period_start=period_start,
                period_end=period_end,
                vacancy_policy=vacancy_policy,
                weight_mode="equal",
                cent_debts=working_debts,
                participant_resident_ids=participant_resident_ids,
                exclude_away=True,
                usage_cents=usage_cents,
            )
            for fl in uflags:
                if fl not in flags:
                    flags.append(fl)
        shares_parts.extend([sup_part, usg_part])

    elif split_strategy == "ha_submeter_kwh":
        sub_part, uflags = _allocate_submeter(
            conn,
            house_id=house_id,
            principal_cents=core_principal_cents,
            period_start=period_start,
            period_end=period_end,
            vacancy_policy=vacancy_policy,
            cent_debts=cent_debts,
            bill_usage_qty=bill_row["usage_quantity"],
            bill_usage_unit=bill_row["usage_unit"],
            submeter_wh_by_resident=submeter_wh_by_resident or {},
            submeter_coverage_pct=submeter_coverage_pct,
            submeter_max_gap_hours=submeter_max_gap_hours,
            participant_resident_ids=participant_resident_ids,
            as_usage=False,
        )
        shares_parts.append(sub_part)
        flags.extend(uflags)

    elif split_strategy == "itemized_lines":
        item_parts, line_allocs, iflags = _allocate_itemized_lines(
            conn,
            house_id=house_id,
            target_principal_cents=base_principal_cents,
            effective_lines=effective_lines,
            period_start=period_start,
            period_end=period_end,
            vacancy_policy=vacancy_policy,
            cent_debts=cent_debts,
            participant_resident_ids=participant_resident_ids,
        )
        shares_parts.extend(item_parts)
        line_allocations.extend(line_allocs)
        flags.extend(iflags)

    if late_fee_cents != 0:
        working_debts_lf = dict(cent_debts)
        for plist in shares_parts:
            for s in plist:
                if s.resident_id is not None:
                    working_debts_lf[s.resident_id] = (
                        working_debts_lf.get(s.resident_id, 0) + s.cent_debt_delta_micro_units
                    )
        hs_fb = conn.execute(
            "SELECT total_vacancy_fallback FROM house_settings WHERE house_id = ?;",
            (house_id,),
        ).fetchone()
        fallback_str = str(hs_fb["total_vacancy_fallback"]) if hs_fb else "charge_house_fund"
        total_fallback: TotalVacancyFallback = (
            "charge_landlord" if fallback_str == "charge_landlord" else "charge_house_fund"
        )
        lf_part = _allocate_late_fee(
            conn,
            house_id=house_id,
            late_fee_cents=late_fee_cents,
            late_fee_policy=late_fee_policy,
            vacancy_policy=vacancy_policy,
            total_vacancy_fallback=total_fallback,
            cent_debts=working_debts_lf,
            participant_resident_ids=participant_resident_ids,
        )
        shares_parts.append(lf_part)

    merged_shares = _merge_computed_shares(shares_parts)
    if sum(s.share_cents for s in merged_shares) != base_principal_cents:
        raise AssertionError("Split conservation invariant violated")

    vacancy_absorbed_cents = sum(
        s.share_cents for s in merged_shares if s.target_type in {"HOUSE_FUND", "LANDLORD"}
    )

    return SplitCalculationResult(
        bill_id=bill_id,
        currency=currency,
        base_currency=base_currency,
        splittable_principal_cents=splittable_principal_cents,
        base_splittable_principal_cents=base_principal_cents,
        personal_excluded_cents=personal_excluded_cents,
        vacancy_absorbed_cents=max(0, vacancy_absorbed_cents),
        late_fee_cents=late_fee_cents,
        shares=tuple(merged_shares),
        line_allocations=tuple(line_allocations),
        flags=tuple(dict.fromkeys(flags)),
    )


def _allocate_submeter(
    conn: sqlite3.Connection,
    *,
    house_id: str,
    principal_cents: int,
    period_start: str | None,
    period_end: str | None,
    vacancy_policy: VacancyPolicy,
    cent_debts: dict[str, int],
    bill_usage_qty: float | None,
    bill_usage_unit: str | None,
    submeter_wh_by_resident: dict[str, int],
    submeter_coverage_pct: float | None,
    submeter_max_gap_hours: float | None,
    participant_resident_ids: list[str] | None,
    as_usage: bool,
) -> tuple[list[ComputedShare], list[str]]:
    flags: list[str] = []
    # Include opted-in residents, residents with active resident_power_meters, and room sub-meter occupants
    opted_in_rows = conn.execute(
        """
        SELECT r.id
        FROM residents r
        JOIN resident_privacy_settings rps ON rps.resident_id = r.id
        WHERE r.house_id = ? AND rps.submeter_attribution_opt_in = 1
        UNION
        SELECT DISTINCT m.resident_id AS id
        FROM resident_power_meters m
        JOIN residents r ON r.id = m.resident_id
        WHERE m.house_id = ? AND m.is_active = 1 AND r.is_active = 1
        UNION
        SELECT DISTINCT o.resident_id AS id
        FROM occupancies o
        JOIN rooms rm ON rm.id = o.room_id
        JOIN residents r ON r.id = o.resident_id
        WHERE rm.house_id = ? AND rm.is_active = 1 AND rm.ha_submeter_entity_id IS NOT NULL
          AND r.role != 'guest';
        """,
        (house_id, house_id, house_id),
    ).fetchall()
    opted_in = {str(r["id"]) for r in opted_in_rows}
    filtered_sub_wh = {
        rid: int(wh)
        for rid, wh in submeter_wh_by_resident.items()
        if int(wh) > 0 and (not opted_in or rid in opted_in)
    }

    if submeter_coverage_pct is not None and submeter_coverage_pct < 95.0:
        flags.append("SUBMETER_INCOMPLETE_DATA")
    if (
        submeter_max_gap_hours is not None
        and submeter_max_gap_hours > 24.0
        and "SUBMETER_INCOMPLETE_DATA" not in flags
    ):
        flags.append("SUBMETER_INCOMPLETE_DATA")

    bill_total_wh = 0
    if bill_usage_qty is not None and float(bill_usage_qty) > 0:
        unit_lower = (bill_usage_unit or "kWh").strip().lower()
        if unit_lower == "wh":
            bill_total_wh = round(float(bill_usage_qty))
        elif unit_lower == "mwh":
            bill_total_wh = round(float(bill_usage_qty) * 1_000_000)
        elif unit_lower == "mj":
            bill_total_wh = round(float(bill_usage_qty) * 1_000_000 / 3600)
        elif unit_lower == "gj":
            bill_total_wh = round(float(bill_usage_qty) * 1_000_000_000 / 3600)
        else:
            bill_total_wh = round(float(bill_usage_qty) * 1000)

    sub_sum_wh = sum(filtered_sub_wh.values())
    if (bill_total_wh > 0 and sub_sum_wh > bill_total_wh) or ("SUBMETER_INCOMPLETE_DATA" in flags):
        if bill_total_wh > 0 and sub_sum_wh > bill_total_wh:
            flags.append("SUBMETER_EXCEEDS_BILL")
        # Fall back cleanly to occupancy-weighted split when submeter data exceeds bill or is incomplete
        shares, pflags = _allocate_equal_or_room_weight(
            conn,
            house_id=house_id,
            principal_cents=principal_cents,
            period_start=period_start,
            period_end=period_end,
            vacancy_policy=vacancy_policy,
            weight_mode="equal",
            cent_debts=cent_debts,
            participant_resident_ids=participant_resident_ids,
            usage_cents=principal_cents if as_usage else None,
        )
        return shares, [*flags, *pflags]

    if not filtered_sub_wh or bill_total_wh <= 0:
        shares, pflags = _allocate_equal_or_room_weight(
            conn,
            house_id=house_id,
            principal_cents=principal_cents,
            period_start=period_start,
            period_end=period_end,
            vacancy_policy=vacancy_policy,
            weight_mode="equal",
            cent_debts=cent_debts,
            participant_resident_ids=participant_resident_ids,
            usage_cents=principal_cents if as_usage else None,
        )
        return shares, [*flags, *pflags]

    rooms, occupancies, fallback_str = load_house_proration_inputs(
        conn,
        house_id,
        period_start=period_start,
        period_end=period_end,
        participant_resident_ids=participant_resident_ids,
    )
    fallback: TotalVacancyFallback = (
        "charge_landlord" if fallback_str == "charge_landlord" else "charge_house_fund"
    )
    if period_start and period_end:
        pror = compute_day_by_day_proration(
            period_start=period_start,
            period_end=period_end,
            rooms=rooms,
            occupancies=occupancies,
            vacancy_policy=vacancy_policy,
            total_vacancy_fallback=fallback,
            weight_mode="equal",
        )
        flags.extend(pror.flags)
        occ_target_fracs = pror.target_fractions
        occ_days = pror.occupied_days_by_resident
        total_days = pror.total_period_days
    else:
        rids = sorted({o.resident_id for o in occupancies} | set(filtered_sub_wh.keys()))
        occ_target_fracs = {f"RESIDENT:{rid}": Fraction(1, len(rids)) for rid in rids}
        occ_days = {rid: 1 for rid in rids}
        total_days = 1

    common_wh = bill_total_wh - sub_sum_wh
    combined_fracs: dict[str, Fraction] = {}
    for target_key, occ_frac in occ_target_fracs.items():
        combined_fracs[target_key] = Fraction(common_wh, bill_total_wh) * occ_frac
    for rid, wh in filtered_sub_wh.items():
        key = f"RESIDENT:{rid}"
        combined_fracs[key] = combined_fracs.get(key, Fraction(0)) + Fraction(wh, bill_total_wh)

    shares_map, deltas_map, weight_ratios = _target_fractions_to_shares(
        principal_cents,
        combined_fracs,
        cent_debts,
        occupied_days=occ_days,
        total_period_days=total_days,
    )
    result: list[ComputedShare] = []
    for target_key in sorted(shares_map.keys()):
        amt = shares_map[target_key]
        wn, wd = weight_ratios.get(target_key, (1, 1))
        if target_key.startswith("RESIDENT:"):
            sub_rid: str | None = target_key.removeprefix("RESIDENT:")
            t_type: Literal["RESIDENT", "HOUSE_FUND", "LANDLORD"] = "RESIDENT"
            delta = deltas_map.get(sub_rid, 0) if sub_rid is not None else 0
            odays = occ_days.get(sub_rid, 0) if sub_rid is not None else 0
        elif target_key == "HOUSE_FUND":
            sub_rid = None
            t_type = "HOUSE_FUND"
            delta = 0
            odays = 0
        else:
            sub_rid = None
            t_type = "LANDLORD"
            delta = 0
            odays = 0
        result.append(
            ComputedShare(
                target_type=t_type,
                resident_id=sub_rid,
                occupied_days=odays,
                total_period_days=total_days,
                weight_numerator=wn,
                weight_denominator=wd,
                supply_share_cents=0,
                usage_share_cents=amt if as_usage else 0,
                share_cents=amt,
                cent_debt_delta_micro_units=delta,
            )
        )
    return result, flags


def _allocate_itemized_lines(
    conn: sqlite3.Connection,
    *,
    house_id: str,
    target_principal_cents: int,
    effective_lines: list[dict[str, Any]],
    period_start: str | None,
    period_end: str | None,
    vacancy_policy: VacancyPolicy,
    cent_debts: dict[str, int],
    participant_resident_ids: list[str] | None,
) -> tuple[list[list[ComputedShare]], list[ComputedLineAllocation], list[str]]:
    shared_lines = [
        line for line in effective_lines if line["allocation_mode"] != "personal_excluded"
    ]
    if not shared_lines:
        # Fallback to equal/house split if no itemized lines exist
        part, fallback_flags = _allocate_equal_or_room_weight(
            conn,
            house_id=house_id,
            principal_cents=target_principal_cents,
            period_start=period_start,
            period_end=period_end,
            vacancy_policy=vacancy_policy,
            weight_mode="equal",
            cent_debts=cent_debts,
            participant_resident_ids=participant_resident_ids,
        )
        return [part], [], fallback_flags

    # Allocate target_principal_cents proportionally across shared lines (handles discounts/FX/taxes)
    raw_sum = sum(int(line["amount_cents"]) for line in shared_lines)
    if raw_sum == target_principal_cents:
        line_principals = [int(line["amount_cents"]) for line in shared_lines]
    elif raw_sum > 0 and all(int(line["amount_cents"]) > 0 for line in shared_lines):
        w_lines = {str(i): int(line["amount_cents"]) for i, line in enumerate(shared_lines)}
        scaled, _ = hamilton_allocate(target_principal_cents, w_lines, {})
        line_principals = [scaled[str(i)] for i in range(len(shared_lines))]
    else:
        # Handle mixed positive/negative lines (e.g. item + discount line)
        line_principals = [int(line["amount_cents"]) for line in shared_lines]
        diff = target_principal_cents - sum(line_principals)
        if diff != 0:
            pos_indices = [i for i, a in enumerate(line_principals) if a > 0]
            if pos_indices:
                w_pos = {str(i): line_principals[i] for i in pos_indices}
                adj_map, _ = hamilton_allocate(diff, w_pos, {})
                for idx_str, delta_c in adj_map.items():
                    line_principals[int(idx_str)] += delta_c
            else:
                line_principals[0] += diff

    working_debts = dict(cent_debts)
    all_parts: list[list[ComputedShare]] = []
    line_allocs: list[ComputedLineAllocation] = []
    flags: list[str] = []

    for line, line_cents in zip(shared_lines, line_principals, strict=True):
        mode = line["allocation_mode"]
        if mode == "subset_split":
            rids = sorted(set(line.get("assigned_resident_ids") or []))
            if not rids:
                raise SplitValidationError("subset_split line requires assigned_resident_ids")
            weights = {rid: 1 for rid in rids}
            shares_map, deltas_map = hamilton_allocate(line_cents, weights, working_debts)
            part = [
                ComputedShare(
                    target_type="RESIDENT",
                    resident_id=rid,
                    occupied_days=1,
                    total_period_days=1,
                    weight_numerator=1,
                    weight_denominator=len(rids),
                    supply_share_cents=0,
                    usage_share_cents=0,
                    share_cents=shares_map[rid],
                    cent_debt_delta_micro_units=deltas_map[rid],
                )
                for rid in rids
            ]
        else:
            part, pflags = _allocate_equal_or_room_weight(
                conn,
                house_id=house_id,
                principal_cents=line_cents,
                period_start=period_start,
                period_end=period_end,
                vacancy_policy=vacancy_policy,
                weight_mode="equal",
                cent_debts=working_debts,
                participant_resident_ids=participant_resident_ids,
            )
            for fl in pflags:
                if fl not in flags:
                    flags.append(fl)

        for s in part:
            if s.resident_id is not None:
                working_debts[s.resident_id] = (
                    working_debts.get(s.resident_id, 0) + s.cent_debt_delta_micro_units
                )
                line_allocs.append(
                    ComputedLineAllocation(
                        line_index=int(line["line_index"]),
                        bill_line_item_id=int(line["id"]) if line.get("id") is not None else None,
                        resident_id=s.resident_id,
                        share_cents=s.share_cents,
                        tax_share_cents=0,
                    )
                )
        all_parts.append(part)

    return all_parts, line_allocs, flags


def _allocate_late_fee(
    conn: sqlite3.Connection,
    *,
    house_id: str,
    late_fee_cents: int,
    late_fee_policy: LateFeePolicy,
    vacancy_policy: VacancyPolicy = "absorb_by_active",
    total_vacancy_fallback: TotalVacancyFallback = "charge_house_fund",
    cent_debts: dict[str, int],
    participant_resident_ids: list[str] | None,
) -> list[ComputedShare]:
    if late_fee_policy == "proportional_to_delinquent_arrears":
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
        delinquent = {str(r["resident_id"]): int(r["bal"]) for r in bal_rows if int(r["bal"]) > 0}
        if delinquent:
            shares_map, deltas_map = hamilton_allocate(late_fee_cents, delinquent, cent_debts)
            total_del = sum(delinquent.values())
            return [
                ComputedShare(
                    target_type="RESIDENT",
                    resident_id=rid,
                    occupied_days=0,
                    total_period_days=1,
                    weight_numerator=delinquent[rid],
                    weight_denominator=total_del,
                    supply_share_cents=0,
                    usage_share_cents=0,
                    share_cents=shares_map[rid],
                    cent_debt_delta_micro_units=deltas_map[rid],
                )
                for rid in sorted(shares_map.keys())
            ]

    if participant_resident_ids is not None:
        rids = sorted(set(participant_resident_ids))
    else:
        res_rows = conn.execute(
            """
            SELECT id FROM residents
            WHERE house_id = ? AND is_active = 1 AND role IN ('admin', 'member')
            ORDER BY id ASC;
            """,
            (house_id,),
        ).fetchall()
        rids = [str(r["id"]) for r in res_rows]
    if not rids:
        target_type: Literal["HOUSE_FUND", "LANDLORD"] = (
            "LANDLORD"
            if (
                vacancy_policy == "charge_landlord"
                or (
                    vacancy_policy == "absorb_by_active"
                    and total_vacancy_fallback == "charge_landlord"
                )
            )
            else "HOUSE_FUND"
        )
        return [
            ComputedShare(
                target_type=target_type,
                resident_id=None,
                occupied_days=0,
                total_period_days=1,
                weight_numerator=1,
                weight_denominator=1,
                supply_share_cents=0,
                usage_share_cents=0,
                share_cents=late_fee_cents,
                cent_debt_delta_micro_units=0,
            )
        ]
    weights = {rid: 1 for rid in rids}
    shares_map, deltas_map = hamilton_allocate(late_fee_cents, weights, cent_debts)
    return [
        ComputedShare(
            target_type="RESIDENT",
            resident_id=rid,
            occupied_days=0,
            total_period_days=1,
            weight_numerator=1,
            weight_denominator=len(rids),
            supply_share_cents=0,
            usage_share_cents=0,
            share_cents=shares_map[rid],
            cent_debt_delta_micro_units=deltas_map[rid],
        )
        for rid in rids
    ]


def advance_recurring_date(current_date: date | str, cadence: str) -> date:
    """Advance recurring schedule date deterministically without month-end overflow."""
    dt = current_date if isinstance(current_date, date) else date.fromisoformat(current_date)
    if cadence == "weekly":
        return dt + timedelta(days=7)
    if cadence == "fortnightly":
        return dt + timedelta(days=14)
    if cadence == "monthly":
        month = dt.month + 1
        year = dt.year + (month - 1) // 12
        month = ((month - 1) % 12) + 1
        return _clamp_day(year, month, dt.day)
    if cadence == "quarterly":
        month = dt.month + 3
        year = dt.year + (month - 1) // 12
        month = ((month - 1) % 12) + 1
        return _clamp_day(year, month, dt.day)
    if cadence == "annual":
        return _clamp_day(dt.year + 1, dt.month, dt.day)
    raise ValueError(f"Unsupported recurring cadence: {cadence!r}")


def _clamp_day(year: int, month: int, day: int) -> date:
    import calendar

    max_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, max_day))
