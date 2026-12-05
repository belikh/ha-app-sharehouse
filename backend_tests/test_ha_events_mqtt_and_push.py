"""Comprehensive tests for HA Core REST/WS client, 10 events, actionable push, MQTT, scheduler & :8097."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from sharehouse.contracts import ServiceRegistry
from sharehouse.db.engine import begin_immediate
from sharehouse.ha.actionable_push import (
    ActionablePushService,
    ActionQueue,
    parse_action_id,
    validate_notification_actions,
)
from sharehouse.ha.core_client import HaCoreClient, TransientStateWriteForbiddenError
from sharehouse.ha.events import CANONICAL_HA_EVENTS, DomainEventBus
from sharehouse.ha.mqtt_discovery import AVAILABILITY_TOPIC, BIRTH_TOPIC, MqttDiscoveryBridge
from sharehouse.ha.scheduler import JobRegistry

INGRESS_CLIENT = ("172.30.32.2", 50000)
CORE_CLIENT = ("172.30.32.1", 52000)


class _FakeMqttClient:
    def __init__(self) -> None:
        self.will: tuple[str, str, int, bool] | None = None
        self.connected_args: tuple[str, int, int] | None = None
        self.subscriptions: list[str] = []
        self.published: list[tuple[str, str, int, bool]] = []
        self.on_connect: Any = None
        self.on_disconnect: Any = None
        self.on_message: Any = None
        self.loop_started = False
        self.loop_stopped = False

    def username_pw_set(self, username: str, password: str | None = None) -> None:
        pass

    def will_set(self, topic: str, payload: str = "", qos: int = 0, retain: bool = False) -> None:
        self.will = (topic, payload, qos, retain)

    def connect(self, host: str, port: int = 1883, keepalive: int = 60) -> None:
        self.connected_args = (host, port, keepalive)
        if self.on_connect:
            self.on_connect(self, None, None, 0)

    def subscribe(self, topic: str, qos: int = 0) -> None:
        self.subscriptions.append(topic)

    def publish(self, topic: str, payload: str = "", qos: int = 0, retain: bool = False) -> None:
        self.published.append((topic, payload, qos, retain))

    def loop_start(self) -> None:
        self.loop_started = True

    def loop_stop(self) -> None:
        self.loop_stopped = True

    def disconnect(self) -> None:
        if self.on_disconnect:
            self.on_disconnect(self, None, None, 0)


async def _seed_core_household(bundle: dict[str, Any]) -> dict[str, str]:
    registry: ServiceRegistry = bundle["registry"]
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    alice_id = "res_alice_01"
    bob_id = "res_bob_01"
    guest_id = "res_gia_01"

    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO house_settings (
                house_id, house_name, default_currency, timezone, vacancy_policy,
                ha_todo_entity_id, ha_calendar_entity_id, created_at, updated_at
            ) VALUES (
                'default', '42 Maple St', 'AUD', 'Australia/Sydney', 'absorb_by_active',
                'todo.house_supplies', 'calendar.sharehouse', ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name, role, is_active,
                ha_notify_service, created_at, updated_at
            ) VALUES
                (?, 'default', 'ha-owner-1', 'Alice', 'Alice Owner', 'admin', 1, 'mobile_app_alice', ?, ?),
                (?, 'default', 'ha-member-1', 'Bob', 'Bob Member', 'member', 1, 'mobile_app_bob', ?, ?);
            """,
            (alice_id, now_iso, now_iso, bob_id, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name, role, is_active,
                expires_at, created_at, updated_at
            ) VALUES (?, 'default', 'ha-unlinked-1', 'Gia', 'Gia Guest', 'guest', 1, ?, ?, ?);
            """,
            (
                guest_id,
                (datetime.now(UTC) + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                now_iso,
                now_iso,
            ),
        )
    return {"alice": alice_id, "bob": bob_id, "guest": guest_id}


@pytest.mark.asyncio
async def test_core_client_forbids_states_writes_and_supports_todo_cal_recorder_and_nfc(
    runtime_bundle: dict[str, Any],
) -> None:
    ids = await _seed_core_household(runtime_bundle)
    registry: ServiceRegistry = runtime_bundle["registry"]

    rest_calls: list[tuple[str, str, Any]] = []
    ws_calls: list[dict[str, Any]] = []

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        rest_calls.append((request.method, request.url.path, body))
        if request.url.path == "/core/api/calendars/calendar.sharehouse":
            return httpx.Response(200, json=[{"uid": "ha-uid-99", "summary": "Bin Night"}])
        if request.url.path == "/core/api/services/todo/get_items":
            return httpx.Response(
                200,
                json={
                    "service_response": {"todo.house_supplies": {"items": [{"summary": "Milk"}]}}
                },
            )
        return httpx.Response(200, json={"ok": True})

    async def _mock_ws(payload: dict[str, Any]) -> dict[str, Any]:
        ws_calls.append(payload)
        if payload["type"] == "recorder/statistics_during_period":
            return {"success": True, "result": {"sensor.grid_kwh": [{"sum": 120.5}]}}
        return {"success": True, "result": None}

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_transport))
    core = HaCoreClient(
        runtime_bundle["options"],
        http_client=async_client,
        ws_requester=_mock_ws,
    )

    # 1. Explicit rejection of POST /core/api/states/*
    with pytest.raises(TransientStateWriteForbiddenError):
        await core.request_rest(
            "POST", "/core/api/states/sensor.sharehouse_test", json_body={"state": "1"}
        )

    # 2. todo.* REST
    await core.todo_add_item("todo.house_supplies", "Dish Soap")
    items = await core.todo_get_items("todo.house_supplies")
    assert items == [{"summary": "Milk"}]

    # 3. calendar REST create + GET uid + WS calendar/event/delete
    await core.calendar_create_event(
        "calendar.sharehouse",
        summary="Bin Night",
        start_date_time="2026-05-01T19:00:00Z",
        end_date_time="2026-05-01T20:00:00Z",
    )
    cal_items = await core.calendar_list_events(
        "calendar.sharehouse", start="2026-05-01T00:00:00Z", end="2026-05-02T00:00:00Z"
    )
    assert cal_items[0]["uid"] == "ha-uid-99"
    await core.calendar_delete_event("calendar.sharehouse", "ha-uid-99")
    assert any(w["type"] == "calendar/event/delete" and w["uid"] == "ha-uid-99" for w in ws_calls)

    # 4. recorder/statistics_during_period WS
    stats = await core.get_recorder_statistics_during_period(
        ["sensor.grid_kwh"], start_time="2026-04-01T00:00:00Z"
    )
    assert stats["sensor.grid_kwh"][0]["sum"] == 120.5

    # 5. NFC tag_scanned verifying event.context.user_id
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO chores (id, house_id, name, assignment_mode, effort_points, nfc_tag_id, is_active, created_at, updated_at)
            VALUES ('ch_nfc', 'default', 'Bins NFC', 'round_robin', 1, 'tag-bin-lid', 1, ?, ?);
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO chore_assignments (id, chore_id, assigned_resident_id, due_at, effort_points_snapshot, status, created_at, updated_at)
            VALUES ('occ_nfc', 'ch_nfc', ?, ?, 1, 'DUE', ?, ?);
            """,
            (ids["bob"], now_iso, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO consumables (id, house_id, name, status, nfc_tag_id, created_at, updated_at)
            VALUES ('cons_nfc', 'default', 'Bin Liners', 'IN_STOCK', 'tag-pantry-1', ?, ?);
            """,
            (now_iso, now_iso),
        )

    with registry.db.raw_connection() as conn:
        nfc_res = await core.handle_tag_scanned(
            conn,
            {"data": {"tag_id": "tag-bin-lid"}, "context": {"user_id": "ha-member-1"}},
            audit=registry.audit,
        )
        assert nfc_res["handled"] is True
        assert nfc_res["kind"] == "chore_completed"
        assert nfc_res["occurrence"]["status"] == "COMPLETED"

        # Pantry NFC restock (idempotent)
        pantry_res = await core.handle_tag_scanned(
            conn,
            {"data": {"tag_id": "tag-pantry-1"}, "context": {"user_id": "ha-member-1"}},
        )
        assert pantry_res["handled"] is True
        assert pantry_res["kind"] == "consumable_restock_flagged"
        row = conn.execute("SELECT status FROM consumables WHERE id = 'cons_nfc';").fetchone()
        assert row is not None and row["status"] == "NEEDED"

    await async_client.aclose()


@pytest.mark.asyncio
async def test_10_canonical_events_and_actionable_push_rbac_and_ios6266(
    runtime_bundle: dict[str, Any],
) -> None:
    ids = await _seed_core_household(runtime_bundle)
    registry: ServiceRegistry = runtime_bundle["registry"]

    fired: list[tuple[str, Any]] = []

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        fired.append((request.url.path, body))
        return httpx.Response(200, json={"ok": True})

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_transport))
    core = HaCoreClient(runtime_bundle["options"], http_client=async_client)
    aq = ActionQueue()
    push = ActionablePushService(
        db=registry.db, core_client=core, action_queue=aq, audit=registry.audit
    )
    bus = DomainEventBus(core_client=core, push_service=push)

    # All 10 canonical sharehouse_* events
    assert len(CANONICAL_HA_EVENTS) == 10
    for ev_name in sorted(CANONICAL_HA_EVENTS):
        await bus.emit_ha_event(ev_name, {"bill_id": "b1", "amount_cents": 100})
    assert len([p for p, _ in fired if p.startswith("/core/api/events/")]) == 10

    # Reject unknown event, PRIVATE_QUARANTINE, and float *_cents
    with pytest.raises(ValueError):
        await bus.emit_ha_event("sharehouse_unknown", {})
    with pytest.raises(ValueError):
        await bus.emit_ha_event(
            "sharehouse_payment_matched", {"visibility_scope": "PRIVATE_QUARANTINE"}
        )
    with pytest.raises(ValueError):
        await bus.emit_ha_event("sharehouse_bill_received", {"new_charges_cents": 12.34})

    # Action grammar & Android 3-action limit
    assert parse_action_id("SH_BILL_42_MARK_PAID") == ("BILL", "42", "MARK_PAID")
    assert parse_action_id("SH_CHORE_occ_19_COMPLETE") == ("CHORE", "occ_19", "COMPLETE")
    with pytest.raises(ValueError):
        validate_notification_actions(
            [
                {"action": "SH_BILL_1_APPROVE", "title": "1"},
                {"action": "SH_BILL_1_DISMISS", "title": "2"},
                {"action": "SH_BILL_1_DISPUTE", "title": "3"},
                {"action": "SH_BILL_1_MARK_PAID", "title": "4"},
            ]
        )

    # Dispatch notification -> mirrors into pending_action_queue + calls notify.mobile_app_bob
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO chores (id, house_id, name, assignment_mode, effort_points, is_active, created_at, updated_at)
            VALUES ('ch_p1', 'default', 'Vacuum', 'round_robin', 3, 1, ?, ?);
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO chore_assignments (id, chore_id, assigned_resident_id, due_at, effort_points_snapshot, status, created_at, updated_at)
            VALUES ('occ_p1', 'ch_p1', ?, ?, 3, 'DUE', ?, ?);
            """,
            (ids["bob"], now_iso, now_iso, now_iso),
        )

    pa_id = await bus.enqueue_actionable_notification(
        resident_id=ids["bob"],
        domain="CHORE",
        entity_id="occ_p1",
        title="Vacuum tonight",
        message="Living room",
        actions=[
            {"action": "SH_CHORE_occ_p1_COMPLETE", "title": "Done"},
            {"action": "SH_CHORE_occ_p1_SWAP", "title": "Swap"},
            {"action": "SH_CHORE_occ_p1_SKIP", "title": "Snooze"},
        ],
    )
    assert pa_id is not None

    with registry.db.raw_connection() as conn:
        # Non-admin member cannot invoke SH_BILL_42_APPROVE
        forb = await push.handle_mobile_app_notification_action(
            conn,
            {
                "data": {"action": "SH_BILL_42_APPROVE"},
                "context": {"user_id": "ha-member-1"},
            },
        )
        assert forb["status"] == "forbidden"

        # Unmapped ha_user_id fails closed
        unauth = await push.handle_mobile_app_notification_action(
            conn,
            {
                "data": {"action": "SH_CHORE_occ_p1_COMPLETE"},
                "context": {"user_id": "unknown-ha-uuid"},
            },
        )
        assert unauth["status"] == "unauthorized"

        # Valid member completes chore via actionable notification -> resolves pending_action_queue & sends receipt clear
        ok = await push.handle_mobile_app_notification_action(
            conn,
            {
                "data": {"action": "SH_CHORE_occ_p1_COMPLETE"},
                "context": {"user_id": "ha-member-1"},
            },
            event_bus=bus,
        )
        assert ok["handled"] is True
        assert ok["occurrence"]["status"] == "COMPLETED"
        pa_row = conn.execute(
            "SELECT status FROM pending_action_queue WHERE id = ?;", (pa_id,)
        ).fetchone()
        assert pa_row is not None and pa_row["status"] == "RESOLVED"
        # Receipt clear notification sent with matching tag & empty actions
        assert any(
            isinstance(b, dict)
            and b.get("data", {}).get("tag") == "SH_CHORE_occ_p1"
            and b.get("data", {}).get("actions") == []
            for p, b in fired
            if p == "/core/api/services/notify/mobile_app_bob"
        )

    await async_client.aclose()


@pytest.mark.asyncio
async def test_mqtt_discovery_want_skip_birth_republish_lwt_and_ghost_cleanup(
    runtime_bundle: dict[str, Any],
) -> None:
    ids = await _seed_core_household(runtime_bundle)
    registry: ServiceRegistry = runtime_bundle["registry"]

    # Case 1: Mosquitto absent (404 from /services/mqtt) -> graceful skip
    def _no_mqtt(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"result": "error"})

    c1 = httpx.AsyncClient(transport=httpx.MockTransport(_no_mqtt))
    core_no = HaCoreClient(runtime_bundle["options"], http_client=c1)
    bridge_no = MqttDiscoveryBridge(
        options=runtime_bundle["options"], db=registry.db, core_client=core_no
    )
    assert await bridge_no.start() is False
    assert bridge_no.is_connected is False
    await c1.aclose()

    # Case 2: Mosquitto present -> Discovery, LWT, Birth republish, Ghost cleanup
    def _with_mqtt(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/services/mqtt":
            return httpx.Response(200, json={"data": {"host": "core-mosquitto", "port": 1883}})
        return httpx.Response(404)

    c2 = httpx.AsyncClient(transport=httpx.MockTransport(_with_mqtt))
    core_ok = HaCoreClient(runtime_bundle["options"], http_client=c2)
    fake_mqtt = _FakeMqttClient()
    bridge = MqttDiscoveryBridge(
        options=runtime_bundle["options"],
        db=registry.db,
        core_client=core_ok,
        mqtt_client_factory=lambda: fake_mqtt,
    )
    assert await bridge.start() is True
    assert bridge.is_connected is True
    assert fake_mqtt.will == (AVAILABILITY_TOPIC, "offline", 1, True)
    assert BIRTH_TOPIC in fake_mqtt.subscriptions

    topics = [t for t, _p, _q, _r in fake_mqtt.published]
    assert "homeassistant/sensor/sharehouse_total_unpaid_bills/config" in topics
    assert f"homeassistant/sensor/sharehouse_resident_{ids['alice']}_net_balance/config" in topics

    # Verify child device references via_device: sharehouse_hub
    alice_cfg_raw = next(
        p
        for t, p, _q, _r in fake_mqtt.published
        if t == f"homeassistant/sensor/sharehouse_resident_{ids['alice']}_net_balance/config"
    )
    alice_cfg = json.loads(alice_cfg_raw)
    assert alice_cfg["device"]["via_device"] == "sharehouse_hub"

    # Simulate Birth topic republish
    before_cnt = len(fake_mqtt.published)
    bridge.handle_incoming_message(BIRTH_TOPIC, "online")
    assert len(fake_mqtt.published) > before_cnt

    # Ghost cleanup publishes empty retained payload ""
    ghost_topics = bridge.remove_resident_entities(ids["bob"])
    assert len(ghost_topics) == 3
    for gt in ghost_topics:
        assert any(t == gt and p == "" and r is True for t, p, _q, r in fake_mqtt.published)

    bridge.stop()
    assert fake_mqtt.loop_stopped is True
    await c2.aclose()


@pytest.mark.asyncio
async def test_scheduler_jobs_and_core_integration_8097_routes(
    runtime_bundle: dict[str, Any],
) -> None:
    ids = await _seed_core_household(runtime_bundle)
    registry: ServiceRegistry = runtime_bundle["registry"]
    core_app = runtime_bundle["core_app"]

    # Verify JobRegistry default jobs & trigger_job_now
    jr = registry.job_registry
    assert isinstance(jr, JobRegistry)
    job_ids = jr.list_jobs()
    for expected in (
        "email_poll",
        "bank_poll",
        "cdr_consent_watchdog",
        "bill_due_reminders",
        "chore_due_reminders",
        "attachment_ttl_purge",
        "recurring_bills_runner",
        "weekly_email_digest",
    ):
        assert expected in job_ids

    # Seed a due SCHEDULED chore + an approved electricity bill
    past_iso = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO chores (id, house_id, name, assignment_mode, effort_points, is_active, created_at, updated_at)
            VALUES ('ch_sched', 'default', 'Mop Floor', 'round_robin', 3, 1, ?, ?);
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO chore_assignments (id, chore_id, assigned_resident_id, due_at, effort_points_snapshot, status, created_at, updated_at)
            VALUES ('occ_sched', 'ch_sched', ?, ?, 3, 'SCHEDULED', ?, ?);
            """,
            (ids["bob"], past_iso, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_name, category, currency, base_currency,
                fx_numerator, fx_denominator, issue_date, due_date, period_start, period_end,
                new_charges_cents, previous_balance_cents, payments_received_cents,
                adjustments_credits_cents, personal_excluded_cents, tax_cents, total_amount_due_cents,
                meter_read_type, payment_method, extraction_tier, confidence_score,
                validation_status, status, usage_quantity, usage_unit, created_at, updated_at
            ) VALUES (
                'bill_e_backfill', 'default', 'AGL', 'electricity', 'AUD', 'AUD',
                1, 1, '2026-04-01', '2026-04-20', '2026-01-01', '2026-03-31',
                31200, 0, 0, 0, 0, 2836, 31200,
                'actual', 'manual', 'template', 0.98, 'PASS', 'APPROVED',
                845.2, 'kWh', ?, ?
            );
            """,
            (now_iso, now_iso),
        )

    await jr.trigger_job_now("chore_due_reminders")
    with registry.db.raw_connection() as conn:
        occ_row = conn.execute(
            "SELECT status FROM chore_assignments WHERE id = 'occ_sched';"
        ).fetchone()
        assert occ_row is not None and occ_row["status"] == "DUE"

    # Verify :8097 CoreIntegrationBearer endpoints
    core_token = "core-hacs-companion-bearer-token-987654"
    registry.vault.create_secret(
        category="core_integration",
        label="HACS Companion",
        plaintext_value=core_token,
        secret_id="sec_core_1",
    )
    core_hdrs = {"Authorization": f"Bearer {core_token}"}
    transport = ASGITransport(app=core_app, client=CORE_CLIENT)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        bs = await client.get("/api/v1/integration/bootstrap", headers=core_hdrs)
        assert bs.status_code == 200
        assert bs.json()["repo_slug_id"] == "d49a5b82_sharehouse"

        eb = await client.get(
            "/api/v1/integration/energy-backfill?category=electricity", headers=core_hdrs
        )
        assert eb.status_code == 200
        assert len(eb.json()) == 1
        assert eb.json()[0]["new_charges_cents"] == 31200
        assert eb.json()[0]["usage"] == {"quantity": 845.2, "unit": "kWh"}

        # Assist intents: guest blocked on financial intent
        g_assist = await client.post(
            "/api/v1/integration/assist-query",
            headers=core_hdrs,
            json={"intent": "who_owes_money", "ha_user_id": "ha-unlinked-1"},
        )
        assert g_assist.status_code == 403

        # Member executes complete_chore & add_supply via Assist
        c_assist = await client.post(
            "/api/v1/integration/assist-query",
            headers=core_hdrs,
            json={
                "intent": "complete_chore",
                "ha_user_id": "ha-member-1",
                "slots": {"chore_name": "Mop"},
            },
        )
        assert c_assist.status_code == 200
        assert c_assist.json()["handled"] is True

        s_assist = await client.post(
            "/api/v1/integration/assist-query",
            headers=core_hdrs,
            json={
                "intent": "add_supply",
                "ha_user_id": "ha-member-1",
                "slots": {"item": "Paper Towels"},
            },
        )
        assert s_assist.status_code == 200
        assert s_assist.json()["handled"] is True

        # Shared core routes on :8097 work
        assert (await client.get("/api/v1/residents", headers=core_hdrs)).status_code == 200
        assert (await client.get("/api/v1/chores", headers=core_hdrs)).status_code == 200
        assert (
            await client.get("/api/v1/chores/occurrences", headers=core_hdrs)
        ).status_code == 200
        assert (await client.get("/api/v1/consumables", headers=core_hdrs)).status_code == 200
        assert (
            await client.post(
                "/api/v1/consumables",
                headers={
                    **core_hdrs,
                    "Idempotency-Key": "22222222-2222-4222-8222-222222222222",
                },
                json={"name": "Sponges", "sync_ha_todo": False},
            )
        ).status_code == 201
        assert (await client.get("/api/v1/calendar/events", headers=core_hdrs)).status_code == 200
        # Non-core routes excluded on :8097
        assert (await client.get("/api/v1/polls", headers=core_hdrs)).status_code == 404

        # :8097 unassigned claimable_pool chore requires completed_by_resident_id (422, no FK error)
        with registry.db.raw_connection() as conn, begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO chores (id, house_id, name, assignment_mode, effort_points, is_active, created_at, updated_at)
                VALUES ('ch_pool', 'default', 'Oven Clean', 'claimable_pool', 5, 1, ?, ?);
                """,
                (now_iso, now_iso),
            )
            conn.execute(
                """
                INSERT INTO chore_assignments (id, chore_id, assigned_resident_id, due_at, effort_points_snapshot, status, created_at, updated_at)
                VALUES ('occ_pool', 'ch_pool', NULL, ?, 5, 'DUE', ?, ?);
                """,
                (now_iso, now_iso, now_iso),
            )
        missing_res = await client.post(
            "/api/v1/chores/occurrences/occ_pool/complete",
            headers=core_hdrs,
            json={"channel": "assist"},
        )
        assert missing_res.status_code == 422

        ok_pool = await client.post(
            "/api/v1/chores/occurrences/occ_pool/complete",
            headers={**core_hdrs, "Idempotency-Key": "33333333-3333-4333-8333-333333333333"},
            json={"completed_by_resident_id": ids["bob"], "channel": "assist"},
        )
        assert ok_pool.status_code == 200
        assert ok_pool.json()["status"] == "COMPLETED"


@pytest.mark.asyncio
async def test_payment_actionable_push_and_mqtt_partial_bill_and_scheduler_leaks(
    runtime_bundle: dict[str, Any],
) -> None:
    ids = await _seed_core_household(runtime_bundle)
    registry: ServiceRegistry = runtime_bundle["registry"]

    class _MockLedger:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def _insert_je(
            self,
            conn: sqlite3.Connection,
            je_id: str,
            entry_type: str,
            resident_id: str,
            amount_cents: int,
            currency: str,
            effective_date: str,
        ) -> str:
            now_s = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            num_row = conn.execute(
                "SELECT COALESCE(MAX(entry_number), 0) + 1 AS n FROM journal_entries;"
            ).fetchone()
            num = int(num_row["n"]) if num_row else 1
            conn.execute(
                """
                INSERT INTO journal_entries (
                    id, house_id, entry_number, entry_type, is_posted,
                    idempotency_key, currency, base_currency, fx_numerator, fx_denominator,
                    effective_date, posted_at_utc, created_by_ha_user_id, memo
                ) VALUES (?, 'default', ?, ?, 0, ?, ?, ?, 1, 1, ?, ?, 'ha-owner-1', 'test');
                """,
                (
                    je_id,
                    num,
                    entry_type,
                    f"idem_{je_id}",
                    currency,
                    currency,
                    effective_date,
                    now_s,
                ),
            )
            conn.execute(
                "INSERT INTO ledger_lines (id, journal_entry_id, account_code, resident_id, debit_cents, credit_cents) VALUES (?, ?, '1010', NULL, ?, 0);",
                (f"lld_{je_id}", je_id, amount_cents),
            )
            conn.execute(
                "INSERT INTO ledger_lines (id, journal_entry_id, account_code, resident_id, debit_cents, credit_cents) VALUES (?, ?, '1100', ?, 0, ?);",
                (f"llc_{je_id}", je_id, resident_id, amount_cents),
            )
            conn.execute("UPDATE journal_entries SET is_posted = 1 WHERE id = ?;", (je_id,))
            return je_id

        def post_payment_inflow(self, conn: sqlite3.Connection, **kwargs: Any) -> str:
            self.calls.append(("inflow", kwargs))
            return self._insert_je(
                conn,
                "je_inflow_1",
                "PAYMENT_INFLOW",
                str(kwargs["resident_id"]),
                int(kwargs["amount_cents"]),
                str(kwargs["currency"]),
                str(kwargs["effective_date"]),
            )

        def post_consumable_purchase(self, conn: sqlite3.Connection, **kwargs: Any) -> str:
            self.calls.append(("consumable", kwargs))
            return self._insert_je(
                conn,
                "je_cons_1",
                "KITTY_SPEND",
                str(kwargs["bought_by_resident_id"]),
                int(kwargs["amount_cents"]),
                str(kwargs["currency"]),
                str(kwargs["effective_date"]),
            )

        def get_resident_balances(
            self, conn: sqlite3.Connection, house_id: str = "default"
        ) -> dict[str, int]:
            return {ids["bob"]: 0}

    mock_ledger = _MockLedger()
    registry.ledger = mock_ledger  # type: ignore[assignment]

    def _mock_transport(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    async_client = httpx.AsyncClient(transport=httpx.MockTransport(_mock_transport))
    core = HaCoreClient(runtime_bundle["options"], http_client=async_client)
    aq = ActionQueue()
    push = ActionablePushService(
        db=registry.db, core_client=core, action_queue=aq, audit=registry.audit
    )
    bus = DomainEventBus(core_client=core, push_service=push)

    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with registry.db.raw_connection() as conn, begin_immediate(conn):
        # Seed a payment_claim + a kiosk-queued consumable + a PARTIALLY_PAID bill
        conn.execute(
            """
            INSERT INTO payment_claims (
                id, house_id, payment_type, status, amount_cents, currency,
                resident_id, bill_ids_json, effective_date, created_by_resident_id,
                created_at, updated_at
            ) VALUES ('pclaim_1', 'default', 'resident_inflow', 'PENDING_CONFIRMATION', 7046, 'AUD', ?, '[]', '2026-04-15', ?, ?, ?);
            """,
            (ids["bob"], ids["bob"], now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO consumables (id, house_id, name, funding_source, status, created_at, updated_at)
            VALUES ('cons_k1', 'default', 'Coffee Beans', 'equal_split', 'NEEDED', ?, ?);
            """,
            (now_iso, now_iso),
        )
        aq.enqueue_pending_action(
            conn,
            resident_id=ids["bob"],
            domain="PAYMENT",
            entity_id="cons_k1",
            entity_version=1,
            title="Confirm Coffee Beans",
            message="Kitchen Kiosk logged Coffee Beans (equal_split, 2200 cents). Confirm to post to ledger.",
            actions=[
                {"action": "SH_PAYMENT_cons_k1_CONFIRM", "title": "Confirm"},
                {"action": "SH_PAYMENT_cons_k1_REJECT", "title": "Dismiss"},
            ],
        )
        conn.execute(
            """
            INSERT INTO bills (
                id, house_id, vendor_name, category, currency, base_currency,
                fx_numerator, fx_denominator, issue_date, due_date,
                new_charges_cents, previous_balance_cents, payments_received_cents,
                adjustments_credits_cents, personal_excluded_cents, tax_cents, total_amount_due_cents,
                meter_read_type, payment_method, extraction_tier, confidence_score,
                validation_status, status, created_at, updated_at
            ) VALUES (
                'bill_part_1', 'default', 'Sydney Water', 'water', 'AUD', 'AUD',
                1, 1, '2026-04-01', '2026-04-30',
                20000, 0, 0, 0, 0, 0, 20000,
                'actual', 'manual', 'template', 0.99, 'PASS', 'PARTIALLY_PAID', ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO bill_splits (
                id, bill_id, target_type, resident_id, share_cents, paid_cents, status, created_at, updated_at
            ) VALUES
                ('bs_p1', 'bill_part_1', 'RESIDENT', ?, 10000, 10000, 'PAID', ?, ?),
                ('bs_p2', 'bill_part_1', 'RESIDENT', ?, 10000, 0, 'OPEN', ?, ?);
            """,
            (ids["alice"], now_iso, now_iso, ids["bob"], now_iso, now_iso),
        )

    with registry.db.raw_connection() as conn:
        # Non-admin cannot confirm PAYMENT
        denied = await push.handle_mobile_app_notification_action(
            conn,
            {
                "data": {"action": "SH_PAYMENT_pclaim_1_CONFIRM"},
                "context": {"user_id": "ha-member-1"},
            },
            event_bus=bus,
            ledger=mock_ledger,
        )
        assert denied["status"] == "forbidden"

        # Admin confirms payment_claim
        res_claim = await push.handle_mobile_app_notification_action(
            conn,
            {
                "data": {"action": "SH_PAYMENT_pclaim_1_CONFIRM"},
                "context": {"user_id": "ha-owner-1"},
            },
            event_bus=bus,
            ledger=mock_ledger,
        )
        assert res_claim["handled"] is True
        assert res_claim["claim_status"] == "CONFIRMED"
        assert res_claim["journal_entry_id"] == "je_inflow_1"

        # Admin confirms kiosk-queued consumable purchase
        res_cons = await push.handle_mobile_app_notification_action(
            conn,
            {
                "data": {"action": "SH_PAYMENT_cons_k1_CONFIRM"},
                "context": {"user_id": "ha-owner-1"},
            },
            event_bus=bus,
            ledger=mock_ledger,
        )
        assert res_cons["handled"] is True
        assert res_cons["consumable_status"] == "IN_STOCK"
        assert res_cons["journal_entry_id"] == "je_cons_1"
        pa_row = conn.execute(
            "SELECT status FROM pending_action_queue WHERE entity_id = 'cons_k1';"
        ).fetchone()
        assert pa_row is not None and pa_row["status"] == "RESOLVED"

    # Verify MQTT total_unpaid_bills subtracts partial payments (20000 - 10000 = 10000)
    fake_mqtt = _FakeMqttClient()
    bridge = MqttDiscoveryBridge(
        options=runtime_bundle["options"],
        db=registry.db,
        core_client=core,
        mqtt_client_factory=lambda: fake_mqtt,
    )
    bridge._client = fake_mqtt
    bridge.publish_all_discovery_and_state()
    unpaid_state = next(
        p for t, p, _q, _r in fake_mqtt.published if t == "sharehouse/hub/total_unpaid_bills/state"
    )
    assert unpaid_state == "100.00"

    # Verify scheduler former_tenant_deactivation_check closes connection cleanly & invokes callback
    assert callable(registry.extra.get("bank_import_watch_callback"))
    called_watch = False

    def _watch_fn() -> None:
        nonlocal called_watch
        called_watch = True

    registry.extra["bank_import_watch_callback"] = _watch_fn
    assert isinstance(registry.job_registry, JobRegistry)
    await registry.job_registry.trigger_job_now("former_tenant_deactivation_check")
    await registry.job_registry.trigger_job_now("bank_import_watch")
    assert called_watch is True

    await async_client.aclose()
