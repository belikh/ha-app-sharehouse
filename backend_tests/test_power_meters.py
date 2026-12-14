"""Comprehensive tests for per-person HA power meters, Recorder telemetry, RBAC & migrations."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from alembic import command
from fastapi.testclient import TestClient

from sharehouse.config import RuntimeOptions
from sharehouse.db.engine import DatabaseManager, begin_immediate
from sharehouse.ha.core_client import HaCoreClient
from sharehouse.ha.submeter import (
    MeterAttributionBinding,
    allocate_entity_wh_by_bps,
    compute_entity_wh_and_completeness,
    resolve_bill_submeter_telemetry,
)

INGRESS_IP = "172.30.32.2"
INGRESS_PATH = "/api/hassio_ingress/abcdef0123456789"


def _ingress_headers(user_id: str) -> dict[str, str]:
    return {
        "X-Remote-User-Id": user_id,
        "X-Ingress-Path": INGRESS_PATH,
    }


def _seed_household(runtime_bundle: dict[str, Any]) -> tuple[TestClient, dict[str, str]]:
    """Bootstrap house with Alice (admin), Bob (member), Carol (member), Dan (guest), Eve (former)."""
    client = TestClient(runtime_bundle["ingress_app"], client=(INGRESS_IP, 50000))
    boot = client.post(
        "/api/v1/auth/bootstrap",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "house_name": "72 Watt Street ShareHouse",
            "default_currency": "AUD",
            "timezone": "Australia/Brisbane",
            "vacancy_policy": "absorb_by_active",
        },
    )
    assert boot.status_code == 201

    r1 = client.post(
        "/api/v1/rooms",
        headers=_ingress_headers("ha-owner-1"),
        json={"name": "Master", "weight_milli": 1000, "base_rent_cents": 30000},
    )
    assert r1.status_code == 201
    r1_id = r1.json()["id"]

    r2 = client.post(
        "/api/v1/rooms",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "name": "Garden",
            "weight_milli": 1000,
            "base_rent_cents": 25000,
            "ha_submeter_entity_id": "sensor.garden_room_kwh",
        },
    )
    assert r2.status_code == 201
    r2_id = r2.json()["id"]

    r3 = client.post(
        "/api/v1/rooms",
        headers=_ingress_headers("ha-owner-1"),
        json={"name": "Studio", "weight_milli": 1000, "base_rent_cents": 25000},
    )
    assert r3.status_code == 201
    r3_id = r3.json()["id"]

    db = runtime_bundle["registry"].db
    with db.raw_connection() as conn, begin_immediate(conn):
        alice_id = str(
            conn.execute("SELECT id FROM residents WHERE ha_user_id = 'ha-owner-1';").fetchone()[
                "id"
            ]
        )
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name, role, is_active, created_at, updated_at
            ) VALUES
                ('res_bob', 'default', 'ha-member-1', 'Bob', 'Bob Member', 'member', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
                ('res_carol', 'default', 'ha-member-2', 'Carol', 'Carol Member', 'member', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
                ('res_guest', 'default', 'ha-guest-1', 'Dan', 'Dan Guest', 'guest', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
                ('res_former', 'default', 'ha-former-1', 'Eve', 'Eve Former', 'former_tenant', 1, '2025-01-01T00:00:00Z', '2025-01-01T00:00:00Z');
            """
        )
        conn.execute(
            """
            INSERT INTO occupancies (
                id, house_id, resident_id, room_id, move_in_date, move_out_date,
                bond_amount_cents, bond_custodian, prepaid_rent_cents, created_at, updated_at
            ) VALUES
                ('occ_alice', 'default', ?, ?, '2026-01-01', NULL, 0, 'statutory_authority', 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
                ('occ_bob', 'default', 'res_bob', ?, '2026-01-01', NULL, 0, 'statutory_authority', 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'),
                ('occ_carol', 'default', 'res_carol', ?, '2026-01-01', NULL, 0, 'statutory_authority', 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
            """,
            (alice_id, r1_id, r2_id, r3_id),
        )

    return client, {
        "alice": alice_id,
        "bob": "res_bob",
        "carol": "res_carol",
        "guest": "res_guest",
        "former": "res_former",
        "r1": r1_id,
        "r2": r2_id,
        "r3": r3_id,
    }


def _hourly_energy_rows(
    start_utc: datetime,
    hours: int,
    *,
    start_sum: float,
    total_delta: float,
    skip_hours: set[int] | None = None,
) -> list[dict[str, Any]]:
    skip = skip_hours or set()
    rows: list[dict[str, Any]] = []
    step = total_delta / max(1, hours - 1) if hours > 1 else total_delta
    for idx in range(hours):
        if idx in skip:
            continue
        t0 = start_utc + timedelta(hours=idx)
        t1 = t0 + timedelta(hours=1)
        val = start_sum + step * idx
        rows.append(
            {
                "start": int(t0.timestamp() * 1000),
                "end": int(t1.timestamp() * 1000),
                "sum": round(val, 6),
                "change": round(step if idx > 0 else 0.0, 6),
                "state": round(val, 6),
            }
        )
    return rows


def _hourly_power_rows(
    start_utc: datetime,
    hours: int,
    *,
    mean_power: float,
    skip_hours: set[int] | None = None,
) -> list[dict[str, Any]]:
    skip = skip_hours or set()
    rows: list[dict[str, Any]] = []
    for idx in range(hours):
        if idx in skip:
            continue
        t0 = start_utc + timedelta(hours=idx)
        t1 = t0 + timedelta(hours=1)
        rows.append(
            {
                "start": int(t0.timestamp() * 1000),
                "end": int(t1.timestamp() * 1000),
                "mean": mean_power,
                "state": mean_power,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# 1. CRUD, RBAC, Validation, Share Limits & Duplicate Rejection
# ---------------------------------------------------------------------------


def test_power_meters_crud_rbac_share_limits_and_audit(runtime_bundle: dict[str, Any]) -> None:
    client, ids = _seed_household(runtime_bundle)

    # Guest & former_tenant forbidden on power meter endpoints
    for ha_uid in ("ha-guest-1", "ha-former-1"):
        assert (
            client.get("/api/v1/power-meters", headers=_ingress_headers(ha_uid)).status_code == 403
        )
        assert (
            client.get("/api/v1/ha/power-meters", headers=_ingress_headers(ha_uid)).status_code
            == 403
        )

    # Admin creates two devices for Alice (normalises entity_id) and one shared device for Alice (60%)
    m1 = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resident_id": ids["alice"],
            "ha_entity_id": "  Sensor.Alice_PC_Energy  ",
            "device_label": "Alice Gaming PC",
            "meter_kind": "energy_kwh",
            "unit_of_measurement": "kWh",
            "attribution_pct_bps": 10000,
        },
    )
    assert m1.status_code == 201
    m1_data = m1.json()
    assert m1_data["ha_entity_id"] == "sensor.alice_pc_energy"
    assert m1_data["resident_id"] == ids["alice"]
    assert m1_data["is_active"] is True

    # Invalid entity_id rejected
    bad_ent = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "ha_entity_id": "not-a-valid-entity!",
            "device_label": "Bad Sensor",
        },
    )
    assert bad_ent.status_code == 422
    assert bad_ent.json()["error_code"] == "invalid_ha_entity_id"

    # Cannot attribute to guest or former_tenant
    bad_role = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resident_id": ids["guest"],
            "ha_entity_id": "sensor.guest_plug_kwh",
            "device_label": "Guest Plug",
        },
    )
    assert bad_role.status_code == 422
    assert bad_role.json()["error_code"] == "invalid_target_resident"

    # Duplicate (house_id, resident_id, ha_entity_id) -> 409
    dup = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resident_id": ids["alice"],
            "ha_entity_id": "sensor.alice_pc_energy",
            "device_label": "Duplicate PC",
        },
    )
    assert dup.status_code == 409
    assert dup.json()["error_code"] == "duplicate_power_meter"

    # Shared device: Alice 60% + Bob 40% succeeds; Carol 1% rejected (>100%)
    shared_a = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resident_id": ids["alice"],
            "ha_entity_id": "sensor.shared_ac_kwh",
            "device_label": "Living Room AC",
            "attribution_pct_bps": 6000,
        },
    )
    assert shared_a.status_code == 201

    # Member (Bob) self-attributes 40% of shared AC (omitting resident_id -> defaults to self)
    shared_b = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-member-1"),
        json={
            "ha_entity_id": "sensor.shared_ac_kwh",
            "device_label": "Living Room AC (Bob share)",
            "attribution_pct_bps": 4000,
        },
    )
    assert shared_b.status_code == 201
    assert shared_b.json()["resident_id"] == ids["bob"]

    # Exceeding 100% rejected with 422 attribution_exceeds_100_percent
    over_100 = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resident_id": ids["carol"],
            "ha_entity_id": "sensor.shared_ac_kwh",
            "device_label": "Living Room AC (Carol)",
            "attribution_pct_bps": 100,
        },
    )
    assert over_100.status_code == 422
    assert over_100.json()["error_code"] == "attribution_exceeds_100_percent"

    # Member RBAC: Bob cannot create for Alice, update Alice's meter, reassign own meter, or delete Alice's meter
    assert (
        client.post(
            "/api/v1/power-meters",
            headers=_ingress_headers("ha-member-1"),
            json={
                "resident_id": ids["alice"],
                "ha_entity_id": "sensor.bob_spoof_kwh",
                "device_label": "Spoof",
            },
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/v1/power-meters/{m1_data['id']}",
            headers=_ingress_headers("ha-member-1"),
            json={"device_label": "Hijacked"},
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/v1/power-meters/{shared_b.json()['id']}",
            headers=_ingress_headers("ha-member-1"),
            json={"resident_id": ids["alice"]},
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/api/v1/power-meters/{m1_data['id']}",
            headers=_ingress_headers("ha-member-1"),
        ).status_code
        == 403
    )

    # PATCH /api/v1/privacy/me remains strictly self-only (422 on resident_id)
    assert (
        client.patch(
            "/api/v1/privacy/me",
            headers=_ingress_headers("ha-owner-1"),
            json={"resident_id": ids["bob"], "submeter_attribution_opt_in": True},
        ).status_code
        == 422
    )

    # Bob pauses his own meter -> frees 40% share -> admin assigns 40% to Carol
    paused_b = client.patch(
        f"/api/v1/power-meters/{shared_b.json()['id']}",
        headers=_ingress_headers("ha-member-1"),
        json={"is_active": False},
    )
    assert paused_b.status_code == 200
    assert paused_b.json()["is_active"] is False

    shared_c = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resident_id": ids["carol"],
            "ha_entity_id": "sensor.shared_ac_kwh",
            "device_label": "Living Room AC (Carol)",
            "attribution_pct_bps": 4000,
        },
    )
    assert shared_c.status_code == 201

    # Re-activating Bob's paused 40% now fails with 422 (>100%)
    reactivate_b = client.patch(
        f"/api/v1/power-meters/{shared_b.json()['id']}",
        headers=_ingress_headers("ha-member-1"),
        json={"is_active": True},
    )
    assert reactivate_b.status_code == 422
    assert reactivate_b.json()["error_code"] == "attribution_exceeds_100_percent"

    # List filters: active-only vs include_inactive & resident_id
    active_only = client.get("/api/v1/power-meters", headers=_ingress_headers("ha-member-1"))
    assert active_only.status_code == 200
    assert len(active_only.json()["items"]) == 3

    with_inactive = client.get(
        f"/api/v1/power-meters?resident_id={ids['bob']}&include_inactive=true",
        headers=_ingress_headers("ha-member-1"),
    )
    assert with_inactive.status_code == 200
    assert len(with_inactive.json()["items"]) == 1
    assert with_inactive.json()["items"][0]["is_active"] is False

    # Admin reassigns Alice's PC to Bob, and deletes Carol's meter
    reassigned = client.patch(
        f"/api/v1/power-meters/{m1_data['id']}",
        headers=_ingress_headers("ha-owner-1"),
        json={"resident_id": ids["bob"], "device_label": "Bob Inherited PC"},
    )
    assert reassigned.status_code == 200
    assert reassigned.json()["resident_id"] == ids["bob"]
    assert reassigned.json()["resident_name"] == "Bob"

    deleted = client.delete(
        f"/api/v1/power-meters/{shared_c.json()['id']}",
        headers=_ingress_headers("ha-owner-1"),
    )
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": shared_c.json()["id"]}

    # Verify audit_events logged CRUD actions
    with runtime_bundle["registry"].db.raw_connection() as conn:
        actions = {
            str(r["action"])
            for r in conn.execute(
                "SELECT action FROM audit_events WHERE entity_type = 'resident_power_meter';"
            ).fetchall()
        }
    assert {"power_meter.created", "power_meter.updated", "power_meter.deleted"} <= actions


# ---------------------------------------------------------------------------
# 2. HA Discovery Filtering (Read-Only) & Offline Graceful Fallback
# ---------------------------------------------------------------------------


def test_ha_power_meter_discovery_filtering_and_offline_fallback(
    runtime_bundle: dict[str, Any],
) -> None:
    client, ids = _seed_household(runtime_bundle)

    # Attribute one sensor first so already_attributed_to is populated
    created = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resident_id": ids["alice"],
            "ha_entity_id": "sensor.ev_charger_energy",
            "device_label": "EV Charger",
            "meter_kind": "energy_kwh",
            "unit_of_measurement": "kWh",
            "attribution_pct_bps": 10000,
        },
    )
    assert created.status_code == 201
    meter_id = created.json()["id"]

    recorded_methods: list[tuple[str, str]] = []
    ha_states_payload = [
        {
            "entity_id": "sensor.ev_charger_energy",
            "state": "412.5",
            "attributes": {
                "friendly_name": "EV Charger Energy",
                "device_class": "energy",
                "state_class": "total_increasing",
                "unit_of_measurement": "kWh",
            },
        },
        {
            "entity_id": "sensor.homelab_rack_power",
            "state": "185",
            "attributes": {
                "friendly_name": "Homelab Rack Power",
                "device_class": "power",
                "state_class": "measurement",
                "unit_of_measurement": "W",
            },
        },
        {
            "entity_id": "sensor.dryer_kw",
            "state": "1.8",
            "attributes": {
                "friendly_name": "Dryer Draw",
                "unit_of_measurement": "kW",
            },
        },
        {
            "entity_id": "sensor.hot_water_mj",
            "state": "42.0",
            "attributes": {
                "friendly_name": "Hot Water MJ",
                "unit_of_measurement": "MJ",
            },
        },
        {
            "entity_id": "sensor.bedroom_temperature",
            "state": "22.4",
            "attributes": {
                "friendly_name": "Bedroom Temp",
                "device_class": "temperature",
                "unit_of_measurement": "°C",
            },
        },
        {
            "entity_id": "switch.desk_plug",
            "state": "on",
            "attributes": {
                "friendly_name": "Desk Switch",
                "device_class": "power",
                "unit_of_measurement": "W",
            },
        },
    ]

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        recorded_methods.append((request.method, request.url.path))
        assert request.method == "GET"
        assert request.url.path == "/core/api/states"
        return httpx.Response(200, json=ha_states_payload)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_transport))
    runtime_bundle["registry"].extra["core_client"] = HaCoreClient(
        runtime_bundle["options"],
        http_client=http_client,
    )

    resp = client.get("/api/v1/ha/power-meters", headers=_ingress_headers("ha-member-1"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True
    assert body["reason"] is None
    assert recorded_methods == [("GET", "/core/api/states")]

    by_id = {e["entity_id"]: e for e in body["entities"]}
    assert set(by_id.keys()) == {
        "sensor.ev_charger_energy",
        "sensor.homelab_rack_power",
        "sensor.dryer_kw",
        "sensor.hot_water_mj",
    }
    assert by_id["sensor.ev_charger_energy"]["suggested_meter_kind"] == "energy_kwh"
    assert by_id["sensor.ev_charger_energy"]["already_attributed_to"] == [
        {
            "meter_id": meter_id,
            "resident_id": ids["alice"],
            "resident_name": "Alice Owner",
            "attribution_pct_bps": 10000,
        }
    ]
    assert by_id["sensor.homelab_rack_power"]["suggested_meter_kind"] == "power_w"
    assert by_id["sensor.dryer_kw"]["suggested_meter_kind"] == "power_w"
    assert by_id["sensor.hot_water_mj"]["suggested_meter_kind"] == "energy_kwh"

    # Offline / connection failure returns available: false gracefully
    def _failing_transport(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    runtime_bundle["registry"].extra["core_client"] = HaCoreClient(
        runtime_bundle["options"],
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_failing_transport)),
    )
    offline = client.get("/api/v1/ha/power-meters", headers=_ingress_headers("ha-owner-1"))
    assert offline.status_code == 200
    assert offline.json()["available"] is False
    assert offline.json()["entities"] == []
    assert offline.json()["reason"]

    # Missing token also returns available: false gracefully
    no_tok_opts = RuntimeOptions(
        data_dir=runtime_bundle["options"].data_dir,
        supervisor_token=None,
        ha_url=None,
        ha_long_lived_token=None,
    )
    runtime_bundle["registry"].extra["core_client"] = HaCoreClient(no_tok_opts)
    no_tok = client.get("/api/v1/ha/power-meters", headers=_ingress_headers("ha-owner-1"))
    assert no_tok.status_code == 200
    assert no_tok.json()["available"] is False
    assert no_tok.json()["entities"] == []


# ---------------------------------------------------------------------------
# 3. Transparency Ledger Visibility & Offboarding Deactivation
# ---------------------------------------------------------------------------


def test_transparency_ledger_dedup_and_offboarding_deactivation(
    runtime_bundle: dict[str, Any],
) -> None:
    client, ids = _seed_household(runtime_bundle)

    # Bob opts in to legacy privacy submeter AND creates an explicit power meter for the same entity + a second device
    assert (
        client.patch(
            "/api/v1/privacy/me",
            headers=_ingress_headers("ha-member-1"),
            json={
                "submeter_attribution_opt_in": True,
                "ha_submeter_entity_ids": ["sensor.bob_desk_kwh", "sensor.bob_legacy_only_kwh"],
            },
        ).status_code
        == 200
    )

    m_desk = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-member-1"),
        json={
            "ha_entity_id": "sensor.bob_desk_kwh",
            "device_label": "Bob Desk Plug",
            "meter_kind": "energy_kwh",
            "attribution_pct_bps": 10000,
        },
    )
    assert m_desk.status_code == 201

    m_heater = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resident_id": ids["bob"],
            "ha_entity_id": "sensor.bob_heater_w",
            "device_label": "Bob Oil Heater",
            "meter_kind": "power_w",
            "unit_of_measurement": "W",
            "attribution_pct_bps": 5000,
        },
    )
    assert m_heater.status_code == 201

    ledger = client.get("/api/v1/privacy/sensors", headers=_ingress_headers("ha-member-1"))
    assert ledger.status_code == 200
    bindings = ledger.json()["bindings"]

    # sensor.bob_desk_kwh must appear ONCE for Bob (deduplicated against resident_privacy_settings)
    bob_desk_entries = [
        b
        for b in bindings
        if b["entity_id"] == "sensor.bob_desk_kwh" and b["opt_in_owner_resident_id"] == ids["bob"]
    ]
    assert len(bob_desk_entries) == 1
    assert bob_desk_entries[0]["source"] == "resident_power_meter"
    assert bob_desk_entries[0]["device_label"] == "Bob Desk Plug"
    assert bob_desk_entries[0]["resident_name"] == "Bob"
    assert bob_desk_entries[0]["meter_kind"] == "energy_kwh"
    assert bob_desk_entries[0]["attribution_pct_bps"] == 10000

    # Legacy-only entity and room submeter still present
    all_ent_ids = {b["entity_id"] for b in bindings}
    assert {
        "sensor.bob_desk_kwh",
        "sensor.bob_heater_w",
        "sensor.bob_legacy_only_kwh",
        "sensor.garden_room_kwh",
    } <= all_ent_ids

    # Offboarding Bob deactivates all his resident_power_meters rows
    off = client.post(
        f"/api/v1/residents/{ids['bob']}/offboard",
        headers=_ingress_headers("ha-owner-1"),
        json={"move_out_date": "2026-06-30"},
    )
    assert off.status_code == 200

    active_bob = client.get(
        f"/api/v1/power-meters?resident_id={ids['bob']}",
        headers=_ingress_headers("ha-owner-1"),
    )
    assert active_bob.status_code == 200
    assert active_bob.json()["items"] == []

    all_bob = client.get(
        f"/api/v1/power-meters?resident_id={ids['bob']}&include_inactive=true",
        headers=_ingress_headers("ha-owner-1"),
    )
    assert len(all_bob.json()["items"]) == 2
    assert all(not item["is_active"] for item in all_bob.json()["items"])

    # Transparency ledger no longer shows Bob's deactivated power meters
    ledger_after = client.get("/api/v1/privacy/sensors", headers=_ingress_headers("ha-owner-1"))
    after_ids = {b["entity_id"] for b in ledger_after.json()["bindings"]}
    assert "sensor.bob_desk_kwh" not in after_ids
    assert "sensor.bob_heater_w" not in after_ids


# ---------------------------------------------------------------------------
# 4. Unit Tests for Energy Delta (Reboot Resilience), Power Integration & Conservation
# ---------------------------------------------------------------------------


def test_energy_units_reboot_resilience_power_integration_and_conservation() -> None:
    t0 = datetime(2026, 3, 1, 0, 0, tzinfo=UTC)
    w_start = t0.timestamp()
    w_end = (t0 + timedelta(hours=24)).timestamp()

    # Energy units: Wh, kWh, MWh, MJ, GJ
    rows_kwh = _hourly_energy_rows(t0, 24, start_sum=100.0, total_delta=25.5)
    wh, cov, gap = compute_entity_wh_and_completeness(
        rows_kwh,
        meter_kind="energy_kwh",
        unit_of_measurement="kWh",
        window_start_ts=w_start,
        window_end_ts=w_end,
    )
    assert wh == 25_500
    assert cov == 100.0
    assert gap == 0.0

    wh_wh, _, _ = compute_entity_wh_and_completeness(
        _hourly_energy_rows(t0, 24, start_sum=500.0, total_delta=1250.0),
        meter_kind="energy_kwh",
        unit_of_measurement="Wh",
        window_start_ts=w_start,
        window_end_ts=w_end,
    )
    assert wh_wh == 1250

    wh_mwh, _, _ = compute_entity_wh_and_completeness(
        _hourly_energy_rows(t0, 24, start_sum=1.0, total_delta=0.05),
        meter_kind="energy_kwh",
        unit_of_measurement="MWh",
        window_start_ts=w_start,
        window_end_ts=w_end,
    )
    assert wh_mwh == 50_000

    wh_mj, _, _ = compute_entity_wh_and_completeness(
        _hourly_energy_rows(t0, 24, start_sum=0.0, total_delta=3.6),
        meter_kind="energy_kwh",
        unit_of_measurement="MJ",
        window_start_ts=w_start,
        window_end_ts=w_end,
    )
    assert wh_mj == 1000

    wh_gj, _, _ = compute_entity_wh_and_completeness(
        _hourly_energy_rows(t0, 24, start_sum=0.0, total_delta=0.036),
        meter_kind="energy_kwh",
        unit_of_measurement="GJ",
        window_start_ts=w_start,
        window_end_ts=w_end,
    )
    assert wh_gj == 10_000

    # Smart-plug reboot mid-period: sum drops from 15.0 -> 0.0 -> 4.0, positive change fallback recovers exact delta
    reboot_rows = [
        {"start": int((t0 + timedelta(hours=0)).timestamp() * 1000), "sum": 10.0, "change": 2.0},
        {"start": int((t0 + timedelta(hours=1)).timestamp() * 1000), "sum": 15.0, "change": 5.0},
        {"start": int((t0 + timedelta(hours=2)).timestamp() * 1000), "sum": 0.0, "change": -15.0},
        {"start": int((t0 + timedelta(hours=3)).timestamp() * 1000), "sum": 4.0, "change": 4.0},
    ]
    wh_reboot, _, _ = compute_entity_wh_and_completeness(
        reboot_rows,
        meter_kind="energy_kwh",
        unit_of_measurement="kWh",
        window_start_ts=w_start,
        window_end_ts=(t0 + timedelta(hours=4)).timestamp(),
    )
    assert wh_reboot == 11_000

    # Power mean integration: W, kW, MW
    wh_pw, cov_pw, gap_pw = compute_entity_wh_and_completeness(
        _hourly_power_rows(t0, 24, mean_power=250.0),
        meter_kind="power_w",
        unit_of_measurement="W",
        window_start_ts=w_start,
        window_end_ts=w_end,
    )
    assert wh_pw == 6000
    assert cov_pw == 100.0
    assert gap_pw == 0.0

    wh_pkw, _, _ = compute_entity_wh_and_completeness(
        _hourly_power_rows(t0, 24, mean_power=1.5),
        meter_kind="power_w",
        unit_of_measurement="kW",
        window_start_ts=w_start,
        window_end_ts=w_end,
    )
    assert wh_pkw == 36_000

    wh_pmw, _, _ = compute_entity_wh_and_completeness(
        _hourly_power_rows(t0, 10, mean_power=0.002),
        meter_kind="power_w",
        unit_of_measurement="MW",
        window_start_ts=w_start,
        window_end_ts=(t0 + timedelta(hours=10)).timestamp(),
    )
    assert wh_pmw == 20_000

    # Largest-remainder conservation for shared 50/50 split of odd Wh (20,001 Wh)
    shared_bindings = [
        MeterAttributionBinding(
            entity_id="sensor.shared_ac_kwh",
            device_label="Shared AC",
            resident_id="alice",
            resident_name="Alice",
            meter_kind="energy_kwh",
            unit_of_measurement="kWh",
            attribution_pct_bps=5000,
            source="resident_power_meter",
        ),
        MeterAttributionBinding(
            entity_id="sensor.shared_ac_kwh",
            device_label="Shared AC",
            resident_id="bob",
            resident_name="Bob",
            meter_kind="energy_kwh",
            unit_of_measurement="kWh",
            attribution_pct_bps=5000,
            source="resident_power_meter",
        ),
    ]
    alloc = allocate_entity_wh_by_bps(20_001, shared_bindings)
    assert sum(alloc.values()) == 20_001
    assert sorted(alloc.values()) == [10_000, 10_001]


# ---------------------------------------------------------------------------
# 5. Room Fallback, Day-Overlap Mapping & Deduplication
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_room_submeter_fallback_overlap_and_explicit_deduplication(
    runtime_bundle: dict[str, Any],
) -> None:
    client, ids = _seed_household(runtime_bundle)

    # Set Garden room (sensor.garden_room_kwh) to be occupied by Bob Jan 1-20 and Carol Jan 21-30
    db = runtime_bundle["registry"].db
    with db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            "UPDATE occupancies SET move_in_date = '2026-01-01', move_out_date = '2026-01-20' WHERE id = 'occ_bob';"
        )
        conn.execute(
            """
            INSERT INTO occupancies (
                id, house_id, resident_id, room_id, move_in_date, move_out_date,
                bond_amount_cents, bond_custodian, prepaid_rent_cents, created_at, updated_at
            ) VALUES (
                'occ_carol_garden', 'default', 'res_carol', ?, '2026-01-21', '2026-01-30',
                0, 'statutory_authority', 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
            );
            """,
            (ids["r2"],),
        )

    tz = ZoneInfo("Australia/Brisbane")
    start_utc = datetime(2026, 1, 1, 0, 0, tzinfo=tz).astimezone(UTC)
    hours = 30 * 24

    async def _ws_mock(cmd: dict[str, Any]) -> dict[str, Any]:
        assert cmd["type"] == "recorder/statistics_during_period"
        return {
            "id": 1,
            "success": True,
            "result": {
                "sensor.garden_room_kwh": _hourly_energy_rows(
                    start_utc, hours, start_sum=10.0, total_delta=30.0
                )
            },
        }

    ha_client = HaCoreClient(runtime_bundle["options"], ws_requester=_ws_mock)
    with db.raw_connection() as conn:
        tel = await resolve_bill_submeter_telemetry(
            conn,
            core_client=ha_client,
            house_id="default",
            period_start="2026-01-01",
            period_end="2026-01-30",
        )
    # 30,000 Wh split 20/30 -> Bob 20,000 Wh, Carol 10,000 Wh
    assert tel.wh_by_resident == {ids["bob"]: 20_000, ids["carol"]: 10_000}
    assert all(b.source == "room_submeter" for b in tel.breakdown)
    assert tel.coverage_pct == 100.0
    assert tel.max_gap_hours == 0.0

    # Now explicitly attribute sensor.garden_room_kwh 100% to Bob in resident_power_meters
    # Room fallback must be deduplicated (never double-counted!)
    res = client.post(
        "/api/v1/power-meters",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "resident_id": ids["bob"],
            "ha_entity_id": "sensor.garden_room_kwh",
            "device_label": "Garden Circuit Explicit",
            "attribution_pct_bps": 10000,
        },
    )
    assert res.status_code == 201

    with db.raw_connection() as conn:
        tel2 = await resolve_bill_submeter_telemetry(
            conn,
            core_client=ha_client,
            house_id="default",
            period_start="2026-01-01",
            period_end="2026-01-30",
        )
    assert tel2.wh_by_resident == {ids["bob"]: 30_000}
    assert len(tel2.breakdown) == 1
    assert tel2.breakdown[0].source == "resident_power_meter"


# ---------------------------------------------------------------------------
# 6. End-to-End split-preview & approve with Mocked HA Recorder + Guardrails
# ---------------------------------------------------------------------------


def test_end_to_end_bill_split_preview_approve_and_guardrails(
    runtime_bundle: dict[str, Any],
) -> None:
    client, ids = _seed_household(runtime_bundle)

    # Clear room submeter on r2 so only explicit per-person meters apply in this scenario
    assert (
        client.patch(
            f"/api/v1/rooms/{ids['r2']}",
            headers=_ingress_headers("ha-owner-1"),
            json={"ha_submeter_entity_id": None},
        ).status_code
        == 200
    )

    # Attribute multiple devices:
    # Alice: PC energy (15 kWh) + Heater power (250 W * 24h = 6 kWh) + 50% of Shared AC (18 kWh -> 9 kWh) = 30 kWh
    # Bob:   50% of Shared AC (18 kWh -> 9 kWh) = 9 kWh
    # Carol: 0 attributed devices -> 0 direct kWh
    for payload in (
        {
            "resident_id": ids["alice"],
            "ha_entity_id": "sensor.alice_pc_kwh",
            "device_label": "Alice PC",
            "meter_kind": "energy_kwh",
            "unit_of_measurement": "kWh",
            "attribution_pct_bps": 10000,
        },
        {
            "resident_id": ids["alice"],
            "ha_entity_id": "sensor.alice_heater_w",
            "device_label": "Alice Heater",
            "meter_kind": "power_w",
            "unit_of_measurement": "W",
            "attribution_pct_bps": 10000,
        },
        {
            "resident_id": ids["alice"],
            "ha_entity_id": "sensor.shared_ac_kwh",
            "device_label": "Shared AC",
            "meter_kind": "energy_kwh",
            "unit_of_measurement": "kWh",
            "attribution_pct_bps": 5000,
        },
        {
            "resident_id": ids["bob"],
            "ha_entity_id": "sensor.shared_ac_kwh",
            "device_label": "Shared AC",
            "meter_kind": "energy_kwh",
            "unit_of_measurement": "kWh",
            "attribution_pct_bps": 5000,
        },
    ):
        assert (
            client.post(
                "/api/v1/power-meters",
                headers=_ingress_headers("ha-owner-1"),
                json=payload,
            ).status_code
            == 201
        )

    # Create a 1-day electricity bill: 100 kWh total, $120.00 = $30 supply + $90 usage
    bill_resp = client.post(
        "/api/v1/bills",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "vendor_name": "Origin Energy",
            "category": "electricity",
            "currency": "AUD",
            "issue_date": "2026-04-02",
            "due_date": "2026-04-20",
            "period_start": "2026-04-01",
            "period_end": "2026-04-01",
            "new_charges_cents": 12000,
            "line_items": [
                {
                    "description": "Daily Supply",
                    "charge_type": "supply_charge",
                    "amount_cents": 3000,
                    "allocation_mode": "house_split",
                },
                {
                    "description": "Usage 100 kWh",
                    "charge_type": "usage_charge",
                    "amount_cents": 9000,
                    "allocation_mode": "house_split",
                },
            ],
        },
    )
    assert bill_resp.status_code == 201
    bill_id = bill_resp.json()["id"]

    # Attach bill usage = 100 kWh
    assert (
        client.patch(
            f"/api/v1/bills/{bill_id}",
            headers=_ingress_headers("ha-owner-1"),
            json={"usage": {"quantity": 100.0, "unit": "kWh"}},
        ).status_code
        == 200
    )

    tz = ZoneInfo("Australia/Brisbane")
    start_utc = datetime(2026, 4, 1, 0, 0, tzinfo=tz).astimezone(UTC)

    async def _ws_complete(cmd: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": 1,
            "success": True,
            "result": {
                "sensor.alice_pc_kwh": _hourly_energy_rows(
                    start_utc, 24, start_sum=50.0, total_delta=15.0
                ),
                "sensor.alice_heater_w": _hourly_power_rows(start_utc, 24, mean_power=250.0),
                "sensor.shared_ac_kwh": _hourly_energy_rows(
                    start_utc, 24, start_sum=200.0, total_delta=18.0
                ),
            },
        }

    runtime_bundle["registry"].extra["core_client"] = HaCoreClient(
        runtime_bundle["options"],
        ws_requester=_ws_complete,
    )

    # 6a. Preview with ha_submeter_kwh ($120.00 = 12000c, 100 kWh):
    # Direct: Alice 30% (3600c), Bob 9% (1080c), Carol 0%
    # Common remainder: 61% (7320c) split 3 ways = 2440c each
    # Total: Alice 6040c, Bob 3520c, Carol 2440c (sum = 12000c)
    prev = client.post(
        f"/api/v1/bills/{bill_id}/split-preview",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "split_strategy": "ha_submeter_kwh",
            "vacancy_policy": "absorb_by_active",
        },
    )
    assert prev.status_code == 200
    pdata = prev.json()
    assert pdata["flags"] == []
    assert len(pdata["submeter_breakdown"]) == 4
    by_res = {s["resident_id"]: s["share_cents"] for s in pdata["shares"]}
    assert by_res == {ids["alice"]: 6040, ids["bob"]: 3520, ids["carol"]: 2440}

    # 6b. Preview with hybrid_supply_plus_usage + use_submeter_kwh=True:
    # Supply 3000c -> 1000c each
    # Usage 9000c: Alice 30% (2700) + 1/3*61% (1830) = 4530c; Bob 9% (810) + 1830 = 2640c; Carol 1830c
    # Total: Alice 5530c, Bob 3640c, Carol 2830c (sum = 12000c)
    prev_hyb = client.post(
        f"/api/v1/bills/{bill_id}/split-preview",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "split_strategy": "hybrid_supply_plus_usage",
            "vacancy_policy": "absorb_by_active",
            "use_submeter_kwh": True,
        },
    )
    assert prev_hyb.status_code == 200
    assert prev_hyb.json()["flags"] == []
    assert len(prev_hyb.json()["submeter_breakdown"]) == 4
    hyb_by_res = {s["resident_id"]: s["share_cents"] for s in prev_hyb.json()["shares"]}
    assert hyb_by_res == {ids["alice"]: 5530, ids["bob"]: 3640, ids["carol"]: 2830}

    # 6c. Guardrail: SUBMETER_EXCEEDS_BILL (total 130 kWh > 100 kWh bill) -> equal fallback (4000c each)
    async def _ws_exceeds(cmd: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": 1,
            "success": True,
            "result": {
                "sensor.alice_pc_kwh": _hourly_energy_rows(
                    start_utc, 24, start_sum=0.0, total_delta=120.0
                ),
                "sensor.alice_heater_w": _hourly_power_rows(start_utc, 24, mean_power=250.0),
                "sensor.shared_ac_kwh": _hourly_energy_rows(
                    start_utc, 24, start_sum=0.0, total_delta=10.0
                ),
            },
        }

    runtime_bundle["registry"].extra["core_client"] = HaCoreClient(
        runtime_bundle["options"],
        ws_requester=_ws_exceeds,
    )
    prev_over = client.post(
        f"/api/v1/bills/{bill_id}/split-preview",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "split_strategy": "ha_submeter_kwh",
            "vacancy_policy": "absorb_by_active",
        },
    )
    assert prev_over.status_code == 200
    assert "SUBMETER_EXCEEDS_BILL" in prev_over.json()["flags"]
    assert {s["resident_id"]: s["share_cents"] for s in prev_over.json()["shares"]} == {
        ids["alice"]: 4000,
        ids["bob"]: 4000,
        ids["carol"]: 4000,
    }

    # 6d. Guardrail: SUBMETER_INCOMPLETE_DATA (< 95% coverage: missing 4 of 24 hours -> 83.33%)
    async def _ws_incomplete(cmd: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": 1,
            "success": True,
            "result": {
                "sensor.alice_pc_kwh": _hourly_energy_rows(
                    start_utc, 24, start_sum=0.0, total_delta=15.0, skip_hours={5, 6, 7, 8}
                ),
                "sensor.alice_heater_w": _hourly_power_rows(start_utc, 24, mean_power=250.0),
                "sensor.shared_ac_kwh": _hourly_energy_rows(
                    start_utc, 24, start_sum=0.0, total_delta=18.0
                ),
            },
        }

    runtime_bundle["registry"].extra["core_client"] = HaCoreClient(
        runtime_bundle["options"],
        ws_requester=_ws_incomplete,
    )
    prev_inc = client.post(
        f"/api/v1/bills/{bill_id}/split-preview",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "split_strategy": "ha_submeter_kwh",
            "vacancy_policy": "absorb_by_active",
        },
    )
    assert prev_inc.status_code == 200
    assert "SUBMETER_INCOMPLETE_DATA" in prev_inc.json()["flags"]
    assert {s["resident_id"]: s["share_cents"] for s in prev_inc.json()["shares"]} == {
        ids["alice"]: 4000,
        ids["bob"]: 4000,
        ids["carol"]: 4000,
    }

    # 6e. Guardrail: >24h continuous gap in a 30-day bill (coverage 95.83% >= 95%, but 30h gap > 24h)
    gap_bill = client.post(
        "/api/v1/bills",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "vendor_name": "Origin Energy",
            "category": "electricity",
            "currency": "AUD",
            "issue_date": "2026-05-02",
            "period_start": "2026-04-01",
            "period_end": "2026-04-30",
            "new_charges_cents": 9000,
        },
    )
    assert gap_bill.status_code == 201
    gap_bill_id = gap_bill.json()["id"]
    assert (
        client.patch(
            f"/api/v1/bills/{gap_bill_id}",
            headers=_ingress_headers("ha-owner-1"),
            json={"usage": {"quantity": 300.0, "unit": "kWh"}},
        ).status_code
        == 200
    )

    async def _ws_30h_gap(cmd: dict[str, Any]) -> dict[str, Any]:
        skip_30 = set(range(100, 130))  # 30 consecutive hours missing out of 720h
        return {
            "id": 1,
            "success": True,
            "result": {
                "sensor.alice_pc_kwh": _hourly_energy_rows(
                    start_utc, 720, start_sum=0.0, total_delta=50.0, skip_hours=skip_30
                ),
                "sensor.alice_heater_w": _hourly_power_rows(start_utc, 720, mean_power=50.0),
                "sensor.shared_ac_kwh": _hourly_energy_rows(
                    start_utc, 720, start_sum=0.0, total_delta=40.0
                ),
            },
        }

    runtime_bundle["registry"].extra["core_client"] = HaCoreClient(
        runtime_bundle["options"],
        ws_requester=_ws_30h_gap,
    )
    prev_gap = client.post(
        f"/api/v1/bills/{gap_bill_id}/split-preview",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "split_strategy": "ha_submeter_kwh",
            "vacancy_policy": "absorb_by_active",
        },
    )
    assert prev_gap.status_code == 200
    assert "SUBMETER_INCOMPLETE_DATA" in prev_gap.json()["flags"]

    # 6f. Explicit submeter_wh_by_resident override works without calling HA Recorder
    prev_override = client.post(
        f"/api/v1/bills/{bill_id}/split-preview",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "split_strategy": "ha_submeter_kwh",
            "vacancy_policy": "absorb_by_active",
            "submeter_wh_by_resident": {ids["alice"]: 40_000},
        },
    )
    assert prev_override.status_code == 200
    assert prev_override.json()["flags"] == []
    # Alice 40% (4800) + 1/3*60% (2400) = 7200; Bob & Carol 2400 each
    assert {s["resident_id"]: s["share_cents"] for s in prev_override.json()["shares"]} == {
        ids["alice"]: 7200,
        ids["bob"]: 2400,
        ids["carol"]: 2400,
    }

    # 6g. End-to-end Approve using live mocked HA Recorder stats
    runtime_bundle["registry"].extra["core_client"] = HaCoreClient(
        runtime_bundle["options"],
        ws_requester=_ws_complete,
    )
    approved = client.post(
        f"/api/v1/bills/{bill_id}/approve",
        headers=_ingress_headers("ha-owner-1"),
        json={
            "split_strategy": "hybrid_supply_plus_usage",
            "vacancy_policy": "absorb_by_active",
            "use_submeter_kwh": True,
        },
    )
    assert approved.status_code == 200
    adata = approved.json()
    assert adata["status"] == "APPROVED"
    approved_shares = {s["resident_id"]: s["share_cents"] for s in adata["shares"]}
    assert approved_shares == {ids["alice"]: 5530, ids["bob"]: 3640, ids["carol"]: 2830}


# ---------------------------------------------------------------------------
# 7. Upgraded 57-Table DB Bootstrap & Alembic 0002 Migration
# ---------------------------------------------------------------------------


def _build_legacy_57_table_db(db_path: Path) -> DatabaseManager:
    """Create a realistic pre-upgrade 57-table SQLite DB stamped at 0001_initial_schema."""
    mgr = DatabaseManager(f"sqlite:///{db_path}")
    mgr.bootstrap_schema()
    with mgr.raw_connection() as conn, begin_immediate(conn):
        conn.execute("DROP TABLE resident_power_meters;")
        cnt = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
        ).fetchone()[0]
        assert cnt == 57
    cfg = mgr.build_alembic_config()
    command.stamp(cfg, "0001_initial_schema")
    return mgr


def _assert_resident_power_meters_schema_and_indexes(conn: sqlite3.Connection) -> None:
    tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='resident_power_meters';"
    ).fetchone()
    assert tbl is not None

    idx_names = {
        str(r["name"])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='resident_power_meters';"
        ).fetchall()
    }
    assert {
        "idx_resident_power_meters_house_id",
        "idx_resident_power_meters_resident_id",
        "idx_resident_power_meters_entity",
    } <= idx_names

    # Verify leading index exists for every ON DELETE CASCADE FK child column
    lead_cols: set[str] = set()
    for idx_row in conn.execute("PRAGMA index_list('resident_power_meters');").fetchall():
        info = conn.execute(f"PRAGMA index_info('{idx_row[1]}');").fetchall()
        if info:
            lead_cols.add(str(info[0][2]))
    for fk in conn.execute("PRAGMA foreign_key_list('resident_power_meters');").fetchall():
        if fk[6] == "CASCADE":
            assert str(fk[3]) in lead_cols


def test_upgraded_57_table_db_bootstrap_and_alembic_migration(tmp_path: Path) -> None:
    # (a) Existing 57-table DB upgraded via DatabaseManager.bootstrap_schema() on startup
    db1 = tmp_path / "legacy_bootstrap.db"
    mgr1 = _build_legacy_57_table_db(db1)
    mgr1.bootstrap_schema()
    with mgr1.raw_connection() as conn:
        _assert_resident_power_meters_schema_and_indexes(conn)
        cnt = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version';"
        ).fetchone()[0]
        assert cnt == 58
    assert mgr1.foreign_key_check() == []
    mgr1.close()

    # (b) Existing 57-table DB upgraded purely via Alembic 0002_resident_power_meters
    db2 = tmp_path / "legacy_alembic.db"
    mgr2 = _build_legacy_57_table_db(db2)
    cfg = mgr2.build_alembic_config()
    command.upgrade(cfg, "head")
    with mgr2.raw_connection() as conn:
        _assert_resident_power_meters_schema_and_indexes(conn)
        rev = conn.execute("SELECT version_num FROM alembic_version;").fetchone()[0]
        assert rev == "0002_resident_power_meters"
    assert mgr2.foreign_key_check() == []

    # Verify downgrade -> re-upgrade idempotency
    command.downgrade(cfg, "0001_initial_schema")
    with mgr2.raw_connection() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='resident_power_meters';"
            ).fetchone()
            is None
        )
    command.upgrade(cfg, "head")
    with mgr2.raw_connection() as conn:
        _assert_resident_power_meters_schema_and_indexes(conn)
        rev2 = conn.execute("SELECT version_num FROM alembic_version;").fetchone()[0]
        assert rev2 == "0002_resident_power_meters"
    assert mgr2.foreign_key_check() == []
    mgr2.close()

    # Verify persistence across a brand-new SQLite connection after close
    fresh_conn = sqlite3.connect(str(db2))
    fresh_conn.row_factory = sqlite3.Row
    try:
        _assert_resident_power_meters_schema_and_indexes(fresh_conn)
        assert (
            fresh_conn.execute("SELECT version_num FROM alembic_version;").fetchone()[0]
            == "0002_resident_power_meters"
        )
    finally:
        fresh_conn.close()
