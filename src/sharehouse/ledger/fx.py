"""Integer-rational FX conversion and 3900 clearing delta helpers."""

from __future__ import annotations


def convert_to_base_cents(
    principal_cents: int,
    *,
    fx_numerator: int = 1,
    fx_denominator: int = 1,
    fx_fee_cents: int = 0,
) -> int:
    """Convert foreign minor-unit principal to base currency via half-up integer arithmetic."""
    if fx_numerator <= 0 or fx_denominator <= 0:
        raise ValueError("FX numerator and denominator must be positive integers")
    if fx_fee_cents < 0:
        raise ValueError("FX fee cents must be non-negative")
    if fx_numerator == 1 and fx_denominator == 1 and fx_fee_cents == 0:
        return principal_cents
    sign = -1 if principal_cents < 0 else 1
    converted = (abs(principal_cents) * fx_numerator + fx_denominator // 2) // fx_denominator
    return sign * converted + fx_fee_cents


def compute_fx_clearing_delta(
    settled_base_amount_cents: int,
    provisional_base_amount_cents: int,
) -> int:
    """Return signed FX clearing delta posted to 3900 Settlement & Rounding Clearing."""
    return settled_base_amount_cents - provisional_base_amount_cents
