"""Day-by-day exact Fraction occupancy proration across all 3 vacancy policies."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from fractions import Fraction
from typing import Literal

from sharehouse.schemas.common import VacancyPolicy

TotalVacancyFallback = Literal["charge_house_fund", "charge_landlord"]
OccupancyWeightMode = Literal["room_weight", "headcount", "equal"]


@dataclass(frozen=True)
class RoomSpec:
    room_id: str
    weight_milli: int
    is_active: bool = True


@dataclass(frozen=True)
class OccupancySpec:
    resident_id: str
    room_id: str
    move_in_date: date
    move_out_date: date | None = None
    weight_override_milli: int | None = None


@dataclass(frozen=True)
class ProrationResult:
    total_period_days: int
    resident_fractions: dict[str, Fraction]
    house_fund_fraction: Fraction
    landlord_fraction: Fraction
    occupied_days_by_resident: dict[str, int]
    flags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def target_fractions(self) -> dict[str, Fraction]:
        """Return exact positive Fraction weights keyed by target tag (resident_id or sentinel)."""
        targets: dict[str, Fraction] = {}
        for rid, frac in self.resident_fractions.items():
            if frac > 0:
                targets[f"RESIDENT:{rid}"] = frac
        if self.house_fund_fraction > 0:
            targets["HOUSE_FUND"] = self.house_fund_fraction
        if self.landlord_fraction > 0:
            targets["LANDLORD"] = self.landlord_fraction
        return targets


def _parse_iso_date(val: date | str) -> date:
    if isinstance(val, date):
        return val
    return date.fromisoformat(val)


def compute_day_by_day_proration(
    *,
    period_start: date | str,
    period_end: date | str,
    rooms: list[RoomSpec],
    occupancies: list[OccupancySpec],
    vacancy_policy: VacancyPolicy = "absorb_by_active",
    total_vacancy_fallback: TotalVacancyFallback = "charge_house_fund",
    weight_mode: OccupancyWeightMode = "room_weight",
) -> ProrationResult:
    """Compute exact day-by-day Fraction occupancy proration over inclusive [period_start, period_end]."""
    start_dt = _parse_iso_date(period_start)
    end_dt = _parse_iso_date(period_end)
    if end_dt < start_dt:
        raise ValueError(f"period_end ({end_dt}) must be >= period_start ({start_dt})")

    total_days = (end_dt - start_dt).days + 1
    active_rooms = {r.room_id: r for r in rooms if r.is_active}
    # Ensure rooms referenced by occupancies are included even if later deactivated
    all_rooms = {r.room_id: r for r in rooms}

    # Build interval boundary dates within [start_dt, end_dt + 1d]
    boundaries: set[date] = {start_dt, end_dt + timedelta(days=1)}
    for occ in occupancies:
        if occ.move_in_date > start_dt and occ.move_in_date <= end_dt:
            boundaries.add(occ.move_in_date)
        if occ.move_out_date is not None:
            after_out = occ.move_out_date + timedelta(days=1)
            if start_dt < after_out <= end_dt:
                boundaries.add(after_out)

    sorted_bounds = sorted(boundaries)

    # House capacity W_house = sum(w_m for active rooms)
    house_weight_milli = sum(r.weight_milli for r in active_rooms.values())
    if house_weight_milli <= 0:
        # Fallback if rooms list was empty or all inactive
        house_weight_milli = sum(r.weight_milli for r in all_rooms.values())
    if house_weight_milli <= 0:
        # No rooms defined at all: treat each resident with weight 1000
        house_weight_milli = 1000

    resident_raw: dict[str, Fraction] = {}
    occupied_days: dict[str, int] = {}
    house_fund_frac = Fraction(0)
    landlord_frac = Fraction(0)
    empty_days = 0

    for idx in range(len(sorted_bounds) - 1):
        slice_start = sorted_bounds[idx]
        slice_end_excl = sorted_bounds[idx + 1]
        slice_days = (slice_end_excl - slice_start).days
        if slice_days <= 0:
            continue

        # Active occupancies on every day in [slice_start, slice_end_excl)
        slice_occs = [
            occ
            for occ in occupancies
            if occ.move_in_date <= slice_start
            and (occ.move_out_date is None or occ.move_out_date >= slice_start)
        ]

        # Group by room_id to compute k_m(d) and room-level active weight
        by_room: dict[str, list[OccupancySpec]] = {}
        for occ in slice_occs:
            by_room.setdefault(occ.room_id, []).append(occ)

        # Deduplicate same resident if overlapping occupancies exist in slice
        resident_room_weights: dict[str, Fraction] = {}
        active_room_weight_sum = 0
        for room_id, room_occs in by_room.items():
            room_spec = all_rooms.get(room_id)
            room_weight = room_spec.weight_milli if room_spec is not None else 1000
            active_room_weight_sum += room_weight
            k_m = len(room_occs)
            for occ in room_occs:
                if occ.weight_override_milli is not None and occ.weight_override_milli < 0:
                    raise ValueError(
                        f"weight_override_milli must be non-negative, got {occ.weight_override_milli}"
                    )
                eff_weight = (
                    Fraction(occ.weight_override_milli, 1)
                    if occ.weight_override_milli is not None
                    else Fraction(room_weight, k_m)
                )
                resident_room_weights[occ.resident_id] = (
                    resident_room_weights.get(occ.resident_id, Fraction(0)) + eff_weight
                )

        for rid in resident_room_weights:
            occupied_days[rid] = occupied_days.get(rid, 0) + slice_days

        if not resident_room_weights:
            empty_days += slice_days
            slice_frac = Fraction(slice_days, total_days)
            if vacancy_policy == "charge_house_fund":
                house_fund_frac += slice_frac
            elif vacancy_policy == "charge_landlord":
                landlord_frac += slice_frac
            # absorb_by_active accumulates nothing on empty days; handled after loop
            continue

        slice_time_frac = Fraction(slice_days, total_days)
        w_active = sum(resident_room_weights.values())
        # Ensure W_house >= active_room_weight_sum (e.g. if an occupied room wasn't marked active)
        effective_house_weight = max(house_weight_milli, active_room_weight_sum)

        if weight_mode in ("equal", "headcount"):
            # Active share is split equally per headcount; vacant room share still uses room-level capacity
            n_active = len(resident_room_weights)
            if vacancy_policy == "absorb_by_active":
                for rid in resident_room_weights:
                    resident_raw[rid] = resident_raw.get(rid, Fraction(0)) + (
                        slice_time_frac * Fraction(1, n_active)
                    )
            else:
                active_house_ratio = Fraction(active_room_weight_sum, effective_house_weight)
                vacant_house_ratio = Fraction(1) - active_house_ratio
                for rid in resident_room_weights:
                    resident_raw[rid] = resident_raw.get(rid, Fraction(0)) + (
                        slice_time_frac * active_house_ratio * Fraction(1, n_active)
                    )
                if vacant_house_ratio > 0:
                    if vacancy_policy == "charge_house_fund":
                        house_fund_frac += slice_time_frac * vacant_house_ratio
                    else:
                        landlord_frac += slice_time_frac * vacant_house_ratio
        else:
            # Room-level weighting: w_r(d) = w_m / k_m(d) (or explicit override)
            n_active = len(resident_room_weights)
            if vacancy_policy == "absorb_by_active":
                if w_active > 0:
                    for rid, w_r in resident_room_weights.items():
                        resident_raw[rid] = resident_raw.get(rid, Fraction(0)) + (
                            slice_time_frac * (w_r / w_active)
                        )
                else:
                    for rid in resident_room_weights:
                        resident_raw[rid] = resident_raw.get(rid, Fraction(0)) + (
                            slice_time_frac * Fraction(1, n_active)
                        )
            else:
                active_house_ratio = Fraction(active_room_weight_sum, effective_house_weight)
                vacant_house_ratio = Fraction(1) - active_house_ratio
                if w_active > 0:
                    for rid, w_r in resident_room_weights.items():
                        resident_raw[rid] = resident_raw.get(rid, Fraction(0)) + (
                            slice_time_frac * active_house_ratio * (w_r / w_active)
                        )
                else:
                    for rid in resident_room_weights:
                        resident_raw[rid] = resident_raw.get(rid, Fraction(0)) + (
                            slice_time_frac * active_house_ratio * Fraction(1, n_active)
                        )
                if vacant_house_ratio > 0:
                    if vacancy_policy == "charge_house_fund":
                        house_fund_frac += slice_time_frac * vacant_house_ratio
                    else:
                        landlord_frac += slice_time_frac * vacant_house_ratio

    flags: list[str] = []

    if vacancy_policy == "absorb_by_active":
        if empty_days == total_days or not resident_raw:
            # 100% period vacancy fallback: ZERO division by zero
            flags.append("TOTAL_PERIOD_VACANCY_NO_OCCUPANTS")
            if total_vacancy_fallback == "charge_landlord":
                landlord_frac = Fraction(1)
                house_fund_frac = Fraction(0)
            else:
                house_fund_frac = Fraction(1)
                landlord_frac = Fraction(0)
        elif empty_days > 0:
            # Partial full-house vacancy gap: rescale occupied-day fractions exactly
            flags.append("FULL_HOUSE_VACANCY_GAP")
            total_occ_frac = sum(resident_raw.values())
            if total_occ_frac > 0:
                resident_raw = {rid: frac / total_occ_frac for rid, frac in resident_raw.items()}
    else:
        if empty_days == total_days or not resident_raw:
            flags.append("TOTAL_PERIOD_VACANCY_NO_OCCUPANTS")
        elif empty_days > 0:
            flags.append("FULL_HOUSE_VACANCY_GAP")

    total_sum = sum(resident_raw.values()) + house_fund_frac + landlord_frac
    if total_sum != Fraction(1):
        raise AssertionError(f"Proration fractions must sum to 1, got {total_sum}")

    return ProrationResult(
        total_period_days=total_days,
        resident_fractions=resident_raw,
        house_fund_fraction=house_fund_frac,
        landlord_fraction=landlord_frac,
        occupied_days_by_resident=occupied_days,
        flags=tuple(flags),
    )
