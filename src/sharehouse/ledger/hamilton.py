"""Exact integer/rational Hamilton (Largest Remainder) allocator with cent-debt tie-breaker."""

from __future__ import annotations

import math
from fractions import Fraction

MICRO_SCALE = 1_000_000


def int_trunc_div(num: int, den: int) -> int:
    """Exact integer division truncated toward zero (zero IEEE 754 floats)."""
    if den <= 0:
        raise ValueError(f"Denominator must be positive, got {den}")
    q, _ = divmod(abs(num), den)
    return -q if num < 0 else q


def fraction_weights_to_int_weights(fractions_by_key: dict[str, Fraction]) -> dict[str, int]:
    """Convert positive exact Fraction weights into exact common-denominator integers."""
    positive_items = {k: v for k, v in fractions_by_key.items() if v > 0}
    if not positive_items:
        return {}
    lcm_den = 1
    for frac in positive_items.values():
        lcm_den = math.lcm(lcm_den, frac.denominator)
    int_weights = {
        k: int(frac.numerator * (lcm_den // frac.denominator)) for k, frac in positive_items.items()
    }
    gcd_all = math.gcd(*int_weights.values())
    if gcd_all > 1:
        int_weights = {k: w // gcd_all for k, w in int_weights.items()}
    return int_weights


def hamilton_allocate(
    principal_cents: int,
    weights: dict[str, int],
    cent_debt_micro_units: dict[str, int] | None = None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Allocate integer minor-unit cents using Hamilton largest-remainder method.

    Returns (share_cents_by_key, cent_debt_delta_micro_units_by_key).
    Positive principal: largest remainder, then LOWEST cent_debt (underpaid most), then key ASC.
    Negative principal (credit note): largest remainder, then HIGHEST cent_debt, then key ASC.
    """
    if not weights:
        if principal_cents != 0:
            raise ValueError("Cannot allocate non-zero principal with empty weights")
        return {}, {}

    for key, weight in weights.items():
        if isinstance(weight, bool) or not isinstance(weight, int) or weight <= 0:
            raise ValueError(f"All Hamilton weights must be positive integers; {key!r}={weight!r}")
    if isinstance(principal_cents, bool) or not isinstance(principal_cents, int):
        raise TypeError("principal_cents must be an exact integer")

    if principal_cents == 0:
        return {k: 0 for k in weights}, {k: 0 for k in weights}

    debts = cent_debt_micro_units or {}
    total_weight = sum(weights.values())
    sign = 1 if principal_cents > 0 else -1
    magnitude = abs(principal_cents)

    floors: dict[str, int] = {}
    remainders: dict[str, int] = {}
    for key, weight in weights.items():
        numerator = magnitude * weight
        floors[key] = numerator // total_weight
        remainders[key] = numerator % total_weight

    leftover = magnitude - sum(floors.values())

    if sign > 0:
        ranked = sorted(
            weights.keys(),
            key=lambda k: (-remainders[k], debts.get(k, 0), k),
        )
    else:
        ranked = sorted(
            weights.keys(),
            key=lambda k: (-remainders[k], -debts.get(k, 0), k),
        )

    winners = set(ranked[:leftover])
    shares: dict[str, int] = {}
    deltas: dict[str, int] = {}
    for key, weight in weights.items():
        mag = floors[key] + (1 if key in winners else 0)
        shares[key] = sign * mag
        deltas[key] = int_trunc_div(
            (shares[key] * total_weight - principal_cents * weight) * MICRO_SCALE,
            total_weight,
        )

    if sum(shares.values()) != principal_cents:
        raise AssertionError("Hamilton conservation invariant violated")
    return shares, deltas
