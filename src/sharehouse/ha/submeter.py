"""Home Assistant power/energy meter discovery and Recorder sub-meter attribution engine."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sharehouse.ha.core_client import HaCoreClient
from sharehouse.ledger.hamilton import hamilton_allocate

logger = logging.getLogger(__name__)

MeterKind = Literal["energy_kwh", "power_w"]
AttributionSource = Literal["resident_power_meter", "privacy_submeter", "room_submeter"]

ENERGY_UNIT_TO_WH: dict[str, Fraction] = {
    "wh": Fraction(1, 1),
    "kwh": Fraction(1000, 1),
    "mwh": Fraction(1_000_000, 1),
    "mj": Fraction(1_000_000, 3600),
    "gj": Fraction(1_000_000_000, 3600),
}

POWER_UNIT_TO_W: dict[str, Fraction] = {
    "w": Fraction(1, 1),
    "kw": Fraction(1000, 1),
    "mw": Fraction(1_000_000, 1),
}

ALL_POWER_METER_UNITS_LOWER: frozenset[str] = frozenset(
    set(ENERGY_UNIT_TO_WH.keys()) | set(POWER_UNIT_TO_W.keys())
)


@dataclass(frozen=True)
class MeterAttributionBinding:
    """Resolved attribution of one HA meter entity to one resident."""

    entity_id: str
    device_label: str
    resident_id: str
    resident_name: str
    meter_kind: MeterKind
    unit_of_measurement: str | None
    attribution_pct_bps: int
    source: AttributionSource
    exact_weight: int | None = None


@dataclass(frozen=True)
class SubmeterBreakdownEntry:
    """Per-device, per-resident telemetry breakdown returned on split previews."""

    entity_id: str
    device_label: str
    resident_id: str
    resident_name: str
    meter_kind: MeterKind
    attribution_pct_bps: int
    wh: int
    coverage_pct: float | None
    max_gap_hours: float | None
    source: AttributionSource

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "device_label": self.device_label,
            "resident_id": self.resident_id,
            "resident_name": self.resident_name,
            "meter_kind": self.meter_kind,
            "attribution_pct_bps": self.attribution_pct_bps,
            "wh": self.wh,
            "coverage_pct": self.coverage_pct,
            "max_gap_hours": self.max_gap_hours,
            "source": self.source,
        }


@dataclass(frozen=True)
class SubmeterTelemetryResult:
    """Aggregated Watt-hour totals and data completeness metrics across queried meters."""

    wh_by_resident: dict[str, int]
    breakdown: tuple[SubmeterBreakdownEntry, ...]
    coverage_pct: float | None
    max_gap_hours: float | None


def is_power_meter_state(state: dict[str, Any]) -> bool:
    """Return True if an HA state dict represents a sensor.* energy or power meter."""
    entity_id = str(state.get("entity_id") or "").strip().lower()
    if not entity_id.startswith("sensor."):
        return False
    attrs = state.get("attributes")
    if not isinstance(attrs, dict):
        return False
    device_class = str(attrs.get("device_class") or "").strip().lower()
    unit = str(attrs.get("unit_of_measurement") or "").strip().lower()
    return device_class in {"energy", "power"} or unit in ALL_POWER_METER_UNITS_LOWER


def infer_meter_kind(
    device_class: str | None,
    unit_of_measurement: str | None,
) -> MeterKind:
    """Infer canonical meter_kind ('energy_kwh' vs 'power_w') from HA metadata."""
    unit_lower = (unit_of_measurement or "").strip().lower()
    if unit_lower in POWER_UNIT_TO_W:
        return "power_w"
    if unit_lower in ENERGY_UNIT_TO_WH:
        return "energy_kwh"
    if (device_class or "").strip().lower() == "power":
        return "power_w"
    return "energy_kwh"


def energy_unit_to_wh_factor(unit_of_measurement: str | None) -> Fraction:
    """Return exact Fraction multiplier converting an energy unit to Watt-hours (Wh)."""
    unit_lower = (unit_of_measurement or "").strip().lower()
    return ENERGY_UNIT_TO_WH.get(unit_lower, Fraction(1000, 1))


def power_unit_to_w_factor(unit_of_measurement: str | None) -> Fraction:
    """Return exact Fraction multiplier converting a power unit to Watts (W)."""
    unit_lower = (unit_of_measurement or "").strip().lower()
    return POWER_UNIT_TO_W.get(unit_lower, Fraction(1, 1))


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _to_float(value: Any) -> float:
    return float(value)


def _parse_stat_ts_seconds(raw: Any) -> float | None:
    """Parse HA Recorder statistic timestamp (epoch ms, epoch s, or ISO-8601) to UTC seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            return None
        # HA Core Recorder WebSocket returns epoch milliseconds (>= 1e11 for modern dates)
        if abs(val) >= 1e11:
            return val / 1000.0
        return val
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC).timestamp()
    return None


def _resolve_period_utc_bounds(
    conn: sqlite3.Connection,
    house_id: str,
    period_start: str,
    period_end: str,
) -> tuple[datetime, datetime]:
    """Convert inclusive local billing dates to [start_utc, end_utc) in house timezone."""
    hs_row = conn.execute(
        "SELECT timezone FROM house_settings WHERE house_id = ?;",
        (house_id,),
    ).fetchone()
    tz_name = str(hs_row["timezone"]) if hs_row and hs_row["timezone"] else "Australia/Sydney"
    try:
        tz: ZoneInfo | Any = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = UTC

    p_start = date.fromisoformat(period_start)
    p_end_exclusive = date.fromisoformat(period_end) + timedelta(days=1)
    start_local = datetime(p_start.year, p_start.month, p_start.day, 0, 0, 0, tzinfo=tz)
    end_local = datetime(
        p_end_exclusive.year, p_end_exclusive.month, p_end_exclusive.day, 0, 0, 0, tzinfo=tz
    )
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def resolve_meter_attribution_bindings(
    conn: sqlite3.Connection,
    *,
    house_id: str = "default",
    period_start: str | None = None,
    period_end: str | None = None,
) -> list[MeterAttributionBinding]:
    """Resolve active meter attributions from resident_power_meters, privacy opt-ins, and rooms."""
    bindings: list[MeterAttributionBinding] = []
    explicit_entities: set[str] = set()

    # (a) Active explicit per-person power meters (0, 1, or N devices per person + shared %)
    pm_rows = conn.execute(
        """
        SELECT m.resident_id, r.display_name AS resident_name, m.ha_entity_id,
               m.device_label, m.meter_kind, m.unit_of_measurement, m.attribution_pct_bps
        FROM resident_power_meters m
        JOIN residents r ON r.id = m.resident_id
        WHERE m.house_id = ? AND m.is_active = 1 AND r.is_active = 1
        ORDER BY m.ha_entity_id ASC, m.resident_id ASC;
        """,
        (house_id,),
    ).fetchall()
    for row in pm_rows:
        ent = str(row["ha_entity_id"]).strip().lower()
        if not ent:
            continue
        explicit_entities.add(ent)
        kind: MeterKind = "power_w" if str(row["meter_kind"]) == "power_w" else "energy_kwh"
        bindings.append(
            MeterAttributionBinding(
                entity_id=ent,
                device_label=str(row["device_label"]),
                resident_id=str(row["resident_id"]),
                resident_name=str(row["resident_name"]),
                meter_kind=kind,
                unit_of_measurement=(
                    str(row["unit_of_measurement"]) if row["unit_of_measurement"] else None
                ),
                attribution_pct_bps=int(row["attribution_pct_bps"]),
                source="resident_power_meter",
            )
        )

    # (b) Opted-in resident_privacy_settings.ha_submeter_entity_ids_json (deduplicated)
    priv_rows = conn.execute(
        """
        SELECT rps.resident_id, r.display_name AS resident_name, rps.ha_submeter_entity_ids_json
        FROM resident_privacy_settings rps
        JOIN residents r ON r.id = rps.resident_id
        WHERE r.house_id = ? AND r.is_active = 1 AND rps.submeter_attribution_opt_in = 1
        ORDER BY rps.resident_id ASC;
        """,
        (house_id,),
    ).fetchall()
    privacy_by_entity: dict[str, list[tuple[str, str]]] = {}
    for row in priv_rows:
        rid = str(row["resident_id"])
        rname = str(row["resident_name"])
        raw_list = json.loads(str(row["ha_submeter_entity_ids_json"] or "[]"))
        if not isinstance(raw_list, list):
            continue
        seen_for_res: set[str] = set()
        for raw_ent in raw_list:
            ent = str(raw_ent).strip().lower()
            if not ent or ent in explicit_entities or ent in seen_for_res:
                continue
            seen_for_res.add(ent)
            privacy_by_entity.setdefault(ent, []).append((rid, rname))

    privacy_entities: set[str] = set(privacy_by_entity.keys())
    for ent in sorted(privacy_by_entity.keys()):
        owners = sorted(privacy_by_entity[ent], key=lambda item: item[0])
        bps_shares, _ = hamilton_allocate(10000, {rid: 1 for rid, _ in owners}, {})
        for rid, rname in owners:
            bps = bps_shares[rid]
            if bps <= 0:
                continue
            bindings.append(
                MeterAttributionBinding(
                    entity_id=ent,
                    device_label=ent,
                    resident_id=rid,
                    resident_name=rname,
                    meter_kind="energy_kwh",
                    unit_of_measurement="kWh",
                    attribution_pct_bps=bps,
                    source="privacy_submeter",
                    exact_weight=1,
                )
            )

    # (c) Active rooms.ha_submeter_entity_id mapped to room occupants during [period_start, period_end]
    room_rows = conn.execute(
        """
        SELECT id, name, ha_submeter_entity_id
        FROM rooms
        WHERE house_id = ? AND is_active = 1 AND ha_submeter_entity_id IS NOT NULL
        ORDER BY id ASC;
        """,
        (house_id,),
    ).fetchall()
    p_start = date.fromisoformat(period_start) if period_start else None
    p_end = date.fromisoformat(period_end) if period_end else None

    for room in room_rows:
        ent = str(room["ha_submeter_entity_id"]).strip().lower()
        if not ent or ent in explicit_entities or ent in privacy_entities:
            continue

        occ_rows = conn.execute(
            """
            SELECT o.resident_id, r.display_name AS resident_name,
                   o.move_in_date, o.move_out_date
            FROM occupancies o
            JOIN residents r ON r.id = o.resident_id
            WHERE o.house_id = ? AND o.room_id = ? AND r.role != 'guest'
            ORDER BY o.resident_id ASC, o.move_in_date ASC;
            """,
            (house_id, str(room["id"])),
        ).fetchall()

        overlap_days: dict[str, int] = {}
        names_by_res: dict[str, str] = {}
        for occ in occ_rows:
            rid = str(occ["resident_id"])
            names_by_res[rid] = str(occ["resident_name"])
            if p_start is not None and p_end is not None:
                o_start = date.fromisoformat(str(occ["move_in_date"]))
                o_end = (
                    date.fromisoformat(str(occ["move_out_date"])) if occ["move_out_date"] else p_end
                )
                eff_start = max(p_start, o_start)
                eff_end = min(p_end, o_end)
                if eff_end >= eff_start:
                    days = (eff_end - eff_start).days + 1
                    overlap_days[rid] = overlap_days.get(rid, 0) + days
            elif occ["move_out_date"] is None:
                overlap_days[rid] = overlap_days.get(rid, 0) + 1

        positive_weights = {rid: days for rid, days in sorted(overlap_days.items()) if days > 0}
        if not positive_weights:
            continue
        bps_shares, _ = hamilton_allocate(10000, positive_weights, {})
        for rid in sorted(positive_weights.keys()):
            bps = bps_shares[rid]
            if bps <= 0:
                continue
            bindings.append(
                MeterAttributionBinding(
                    entity_id=ent,
                    device_label=f"{room['name']} sub-meter",
                    resident_id=rid,
                    resident_name=names_by_res[rid],
                    meter_kind="energy_kwh",
                    unit_of_measurement="kWh",
                    attribution_pct_bps=bps,
                    source="room_submeter",
                    exact_weight=positive_weights[rid],
                )
            )

    return bindings


def compute_entity_wh_and_completeness(
    rows: list[dict[str, Any]],
    *,
    meter_kind: MeterKind,
    unit_of_measurement: str | None,
    window_start_ts: float,
    window_end_ts: float,
) -> tuple[int, float, float]:
    """Compute integer Watt-hours, coverage_pct, and max_gap_hours for one Recorder entity."""
    expected_seconds = max(3600.0, window_end_ts - window_start_ts)
    expected_hours = expected_seconds / 3600.0

    if not rows:
        return 0, 0.0, round(expected_hours, 2)

    parsed_rows: list[tuple[float | None, float | None, dict[str, Any]]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        s_ts = _parse_stat_ts_seconds(row.get("start"))
        e_ts = _parse_stat_ts_seconds(row.get("end"))
        if s_ts is not None and (e_ts is None or e_ts <= s_ts):
            e_ts = s_ts + 3600.0
        parsed_rows.append((s_ts, e_ts, row))

    if not parsed_rows:
        return 0, 0.0, round(expected_hours, 2)

    if all(item[0] is not None for item in parsed_rows):
        parsed_rows.sort(key=lambda item: float(item[0] or 0.0))

    sorted_dicts = [item[2] for item in parsed_rows]

    # 1. Completeness: coverage_pct and max_gap_hours across [window_start_ts, window_end_ts]
    intervals: list[tuple[float, float]] = [
        (s_ts, e_ts)
        for s_ts, e_ts, _ in parsed_rows
        if s_ts is not None and e_ts is not None and e_ts > s_ts
    ]
    if not intervals:
        coverage_pct = round(min(100.0, (len(sorted_dicts) / expected_hours) * 100.0), 2)
        max_gap_hours = round(max(0.0, expected_hours - len(sorted_dicts)), 2)
    else:
        clamped: list[tuple[float, float]] = []
        for s_ts, e_ts in sorted(intervals):
            cs = max(window_start_ts, s_ts)
            ce = min(window_end_ts, e_ts)
            if ce > cs:
                clamped.append((cs, ce))
        if not clamped:
            coverage_pct = 0.0
            max_gap_hours = round(expected_hours, 2)
        else:
            merged: list[tuple[float, float]] = [clamped[0]]
            for cs, ce in clamped[1:]:
                prev_s, prev_e = merged[-1]
                if cs <= prev_e:
                    merged[-1] = (prev_s, max(prev_e, ce))
                else:
                    merged.append((cs, ce))
            covered_seconds = sum(ce - cs for cs, ce in merged)
            coverage_pct = round(
                min(100.0, max(0.0, (covered_seconds / expected_seconds) * 100.0)), 2
            )
            gaps = [
                max(0.0, merged[0][0] - window_start_ts),
                max(0.0, window_end_ts - merged[-1][1]),
            ]
            for prev_int, next_int in zip(merged, merged[1:], strict=False):
                gaps.append(max(0.0, next_int[0] - prev_int[1]))
            max_gap_hours = round(max(gaps) / 3600.0, 2)

    # 2. Exact integer Watt-hours
    if meter_kind == "power_w":
        w_factor = float(power_unit_to_w_factor(unit_of_measurement))
        total_wh = 0.0
        for s_ts, e_ts, row in parsed_rows:
            raw_power = row.get("mean") if _is_finite_number(row.get("mean")) else row.get("state")
            if not _is_finite_number(raw_power):
                continue
            power_val = max(0.0, _to_float(raw_power))
            bucket_hours = (
                (e_ts - s_ts) / 3600.0
                if (s_ts is not None and e_ts is not None and e_ts > s_ts)
                else 1.0
            )
            total_wh += power_val * w_factor * bucket_hours
        return max(0, round(total_wh)), coverage_pct, max_gap_hours

    # meter_kind == "energy_kwh"
    wh_factor = float(energy_unit_to_wh_factor(unit_of_measurement))
    sum_vals = [_to_float(r["sum"]) for r in sorted_dicts if _is_finite_number(r.get("sum"))]
    change_vals = [
        _to_float(r["change"]) for r in sorted_dicts if _is_finite_number(r.get("change"))
    ]
    positive_changes = [c for c in change_vals if c > 0.0]

    delta_units = 0.0
    if len(sum_vals) >= 2 and all(
        nxt >= cur for cur, nxt in zip(sum_vals, sum_vals[1:], strict=False)
    ):
        delta_units = sum_vals[-1] - sum_vals[0]
        if delta_units == 0.0 and positive_changes:
            delta_units = sum(positive_changes)
    elif positive_changes:
        # Reboot-resilient positive change sum fallback
        delta_units = sum(positive_changes)
    elif len(sum_vals) >= 2:
        # Non-monotonic sum without change column: accumulate positive steps + post-reboot counts
        accum = 0.0
        for prev_val, cur_val in zip(sum_vals, sum_vals[1:], strict=False):
            if cur_val >= prev_val:
                accum += cur_val - prev_val
            elif cur_val > 0.0:
                accum += cur_val
        delta_units = accum
    else:
        state_vals = [
            _to_float(r["state"]) for r in sorted_dicts if _is_finite_number(r.get("state"))
        ]
        if len(state_vals) >= 2:
            accum = 0.0
            for prev_val, cur_val in zip(state_vals, state_vals[1:], strict=False):
                if cur_val >= prev_val:
                    accum += cur_val - prev_val
                elif cur_val > 0.0:
                    accum += cur_val
            delta_units = accum

    return max(0, round(delta_units * wh_factor)), coverage_pct, max_gap_hours


def allocate_entity_wh_by_bps(
    total_wh: int,
    bindings: list[MeterAttributionBinding],
) -> dict[str, int]:
    """Scale one entity's Wh by attribution_pct_bps with largest-remainder conservation."""
    if total_wh <= 0 or not bindings:
        return {b.resident_id: 0 for b in bindings}

    # For room/privacy multi-occupant bindings carrying exact integer weights (e.g. overlap days),
    # allocate 100% of total_wh directly without intermediate bps quantisation loss.
    if all(b.exact_weight is not None and b.exact_weight > 0 for b in bindings):
        exact_weights: dict[str, int] = {}
        for b in bindings:
            assert b.exact_weight is not None
            exact_weights[b.resident_id] = exact_weights.get(b.resident_id, 0) + b.exact_weight
        allocated_exact, _ = hamilton_allocate(total_wh, exact_weights, {})
        return allocated_exact

    # Combine bps if a resident ever appeared more than once for the same entity
    bps_by_res: dict[str, int] = {}
    for b in bindings:
        bps_by_res[b.resident_id] = bps_by_res.get(b.resident_id, 0) + b.attribution_pct_bps

    total_bps = sum(bps_by_res.values())
    if total_bps <= 0:
        return {rid: 0 for rid in bps_by_res}

    capped_bps = min(total_bps, 10000)
    attributed_total_wh = round(Fraction(total_wh * capped_bps, 10000))
    if attributed_total_wh <= 0:
        return {rid: 0 for rid in bps_by_res}

    allocated, _ = hamilton_allocate(attributed_total_wh, bps_by_res, {})
    return allocated


async def resolve_bill_submeter_telemetry(
    conn: sqlite3.Connection,
    *,
    core_client: HaCoreClient | None,
    house_id: str = "default",
    period_start: str | None,
    period_end: str | None,
) -> SubmeterTelemetryResult:
    """Query HA Recorder for all active household meter attributions over [period_start, period_end]."""
    bindings = resolve_meter_attribution_bindings(
        conn,
        house_id=house_id,
        period_start=period_start,
        period_end=period_end,
    )
    if not bindings or not period_start or not period_end:
        return SubmeterTelemetryResult(
            wh_by_resident={},
            breakdown=(),
            coverage_pct=None,
            max_gap_hours=None,
        )

    start_utc, end_utc = _resolve_period_utc_bounds(conn, house_id, period_start, period_end)
    start_iso = start_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = end_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    window_start_ts = start_utc.timestamp()
    window_end_ts = end_utc.timestamp()
    expected_hours = round(max(1.0, (window_end_ts - window_start_ts) / 3600.0), 2)

    # Group bindings by entity_id so each HA statistic_id is queried once
    bindings_by_entity: dict[str, list[MeterAttributionBinding]] = {}
    for b in bindings:
        bindings_by_entity.setdefault(b.entity_id, []).append(b)
    entity_ids = sorted(bindings_by_entity.keys())

    stats_by_entity: dict[str, Any] = {}
    recorder_failed = False
    if core_client is None:
        recorder_failed = True
    else:
        try:
            stats_by_entity = await core_client.get_recorder_statistics_during_period(
                entity_ids,
                start_time=start_iso,
                end_time=end_iso,
                period="hour",
                types=["sum", "change", "mean", "state"],
            )
        except Exception as exc:
            logger.warning("HA Recorder sub-meter telemetry unavailable: %s", exc)
            recorder_failed = True

    wh_by_resident: dict[str, int] = {}
    breakdown_entries: list[SubmeterBreakdownEntry] = []
    entity_coverages: list[float] = []
    entity_max_gaps: list[float] = []

    for ent in entity_ids:
        ent_bindings = bindings_by_entity[ent]
        primary = ent_bindings[0]
        eff_unit = next(
            (b.unit_of_measurement for b in ent_bindings if b.unit_of_measurement),
            primary.unit_of_measurement,
        )
        if recorder_failed:
            raw_wh = 0
            cov_pct = 0.0
            gap_hrs = expected_hours
        else:
            raw_rows = stats_by_entity.get(ent)
            rows_list = list(raw_rows) if isinstance(raw_rows, list) else []
            raw_wh, cov_pct, gap_hrs = compute_entity_wh_and_completeness(
                rows_list,
                meter_kind=primary.meter_kind,
                unit_of_measurement=eff_unit,
                window_start_ts=window_start_ts,
                window_end_ts=window_end_ts,
            )

        entity_coverages.append(cov_pct)
        entity_max_gaps.append(gap_hrs)
        per_res_wh = allocate_entity_wh_by_bps(raw_wh, ent_bindings)

        for b in ent_bindings:
            res_wh = per_res_wh.get(b.resident_id, 0)
            wh_by_resident[b.resident_id] = wh_by_resident.get(b.resident_id, 0) + res_wh
            breakdown_entries.append(
                SubmeterBreakdownEntry(
                    entity_id=b.entity_id,
                    device_label=b.device_label,
                    resident_id=b.resident_id,
                    resident_name=b.resident_name,
                    meter_kind=b.meter_kind,
                    attribution_pct_bps=b.attribution_pct_bps,
                    wh=res_wh,
                    coverage_pct=cov_pct,
                    max_gap_hours=gap_hrs,
                    source=b.source,
                )
            )

    overall_coverage = min(entity_coverages) if entity_coverages else None
    overall_max_gap = max(entity_max_gaps) if entity_max_gaps else None
    return SubmeterTelemetryResult(
        wh_by_resident=wh_by_resident,
        breakdown=tuple(breakdown_entries),
        coverage_pct=overall_coverage,
        max_gap_hours=overall_max_gap,
    )
