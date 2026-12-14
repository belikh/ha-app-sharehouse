"""Tests for Sprint 14 standalone mode, HA LLAT fallback, cold/hot SQLite backup drills & benchmarks."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets
import yaml

from sharehouse.api.app import build_shared_runtime
from sharehouse.config import RuntimeOptions, load_runtime_options
from sharehouse.db.engine import DatabaseManager, begin_immediate
from sharehouse.ha.core_client import HaCoreClient, TransientStateWriteForbiddenError
from sharehouse.main import build_listener_specs, serve_all
from sharehouse.security.audit import AuditLogger
from sharehouse.security.auth_portal import hash_password
from sharehouse.security.vault import SecretVault, VaultAuthError

ROOT = Path(__file__).resolve().parents[1]
BACKUP_PRE_SH = ROOT / "sharehouse" / "rootfs" / "usr" / "local" / "bin" / "backup-pre.sh"
BACKUP_POST_SH = ROOT / "sharehouse" / "rootfs" / "usr" / "local" / "bin" / "backup-post.sh"
INIT_SH = (
    ROOT
    / "sharehouse"
    / "rootfs"
    / "etc"
    / "s6-overlay"
    / "s6-rc.d"
    / "init-sharehouse"
    / "init.sh"
)
DOCKER_COMPOSE_STANDALONE = ROOT / "docker-compose.standalone.yml"
ENV_STANDALONE_EXAMPLE = ROOT / ".env.standalone.example"


def _asgi_client(
    app: Any,
    *,
    client_ip: str = "127.0.0.1",
    scheme: str = "https",
) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=(client_ip, 50000))
    return httpx.AsyncClient(transport=transport, base_url=f"{scheme}://testserver")


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed_household_with_ledger_and_audit(
    db: DatabaseManager,
    audit: AuditLogger,
    vault: SecretVault,
    *,
    bill_count: int = 12,
) -> dict[str, Any]:
    """Seed realistic household rows, sealed balanced ledger entries, vault secret, and audit chain."""
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    secret_meta = vault.create_secret(
        category="bank_up",
        label="Up Bank Personal Access Token",
        plaintext_value="up:yeah:drill_secret_token_987654321",
    )

    with db.raw_connection() as conn, begin_immediate(conn):
        conn.execute(
            """
            INSERT INTO house_settings (
                house_id, house_name, default_currency, timezone, vacancy_policy,
                created_at, updated_at
            ) VALUES (
                'default', '42 Maple ShareHouse', 'AUD', 'Australia/Brisbane', 'absorb_by_active',
                ?, ?
            );
            """,
            (now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO residents (
                id, house_id, ha_user_id, display_name, full_name, email, role, is_active,
                created_at, updated_at
            ) VALUES
                ('res_alice', 'default', 'ha-owner-1', 'Alice', 'Alice Owner', 'alice@example.com', 'admin', 1, ?, ?),
                ('res_bob', 'default', 'ha-member-1', 'Bob', 'Bob Member', 'bob@example.com', 'member', 1, ?, ?);
            """,
            (now_iso, now_iso, now_iso, now_iso),
        )

        for idx in range(1, bill_count + 1):
            bill_id = f"bill_drill_{idx:03d}"
            je_id = f"je_drill_{idx:03d}"
            amount_cents = 10000 + (idx * 250)
            half_a = amount_cents // 2
            half_b = amount_cents - half_a

            conn.execute(
                """
                INSERT INTO bills (
                    id, house_id, vendor_name, category, currency,
                    issue_date, due_date, period_start, period_end,
                    new_charges_cents, previous_balance_cents, payments_received_cents,
                    adjustments_credits_cents, tax_cents, total_amount_due_cents,
                    extraction_tier, confidence_score, validation_status, status,
                    approved_by_resident_id, approved_at, created_at, updated_at
                ) VALUES (
                    ?, 'default', 'Origin Energy', 'electricity', 'AUD',
                    '2026-04-15', '2026-05-06', '2026-01-14', '2026-04-13',
                    ?, 0, 0, 0, 900, ?,
                    'template', 0.99, 'PASS', 'APPROVED',
                    'res_alice', ?, ?, ?
                );
                """,
                (bill_id, amount_cents, amount_cents, now_iso, now_iso, now_iso),
            )
            conn.execute(
                """
                INSERT INTO journal_entries (
                    id, house_id, entry_number, entry_type, is_posted, bill_id,
                    idempotency_key, currency, base_currency, effective_date,
                    posted_at_utc, created_by_ha_user_id, memo
                ) VALUES (
                    ?, 'default', ?, 'BILL_POST', 0, ?,
                    ?, 'AUD', 'AUD', '2026-04-15',
                    ?, 'ha-owner-1', 'Backup drill bill post'
                );
                """,
                (je_id, idx, bill_id, f"idem-drill-{idx}", now_iso),
            )
            conn.execute(
                """
                INSERT INTO ledger_lines (
                    id, journal_entry_id, account_code, resident_id, debit_cents, credit_cents
                ) VALUES
                    (?, ?, '1100', 'res_alice', ?, 0),
                    (?, ?, '1100', 'res_bob', ?, 0),
                    (?, ?, '2010', NULL, 0, ?);
                """,
                (
                    f"ll_a_{idx:03d}",
                    je_id,
                    half_a,
                    f"ll_b_{idx:03d}",
                    je_id,
                    half_b,
                    f"ll_c_{idx:03d}",
                    je_id,
                    amount_cents,
                ),
            )
            # Two-phase seal activating SQLite balance & immutability triggers
            conn.execute("UPDATE journal_entries SET is_posted = 1 WHERE id = ?;", (je_id,))
            audit.log_event(
                conn,
                actor_ha_user_id="ha-owner-1",
                actor_resident_id="res_alice",
                actor_display_name="Alice",
                auth_channel="ingress",
                action="bill.approved",
                entity_type="bill",
                entity_id=bill_id,
                diff={"amount_cents": amount_cents, "journal_entry_id": je_id},
                in_existing_transaction=True,
            )

    return {
        "secret_id": secret_meta.id,
        "secret_plaintext": "up:yeah:drill_secret_token_987654321",
        "bill_count": bill_count,
        "journal_count": bill_count,
        "ledger_line_count": bill_count * 3,
        "audit_count": bill_count,
    }


def _adapt_container_script(script_text: str, data_dir: Path) -> str:
    """Rewrite container /data paths and strip root-only chown calls for non-root bash testing."""
    adapted = script_text.replace("/data", str(data_dir))
    adapted = re.sub(
        r"^[ \t]*chown[ \t]+[^\n]+$",
        "true # chown skipped in unprivileged test sandbox",
        adapted,
        flags=re.MULTILINE,
    )
    return adapted


def _extract_init_snapshot_guard_script(data_dir: Path) -> str:
    """Extract section #4 (Snapshot-Restore Guard) verbatim from init-sharehouse/init.sh."""
    raw = INIT_SH.read_text(encoding="utf-8")
    start_marker = "# 4. Snapshot-Restore Guard"
    end_marker = "# Ensure existing DB files belong to sharehouse:sharehouse"
    assert start_marker in raw, "Snapshot-Restore Guard section missing from init.sh"
    assert end_marker in raw, "Post-guard section missing from init.sh"
    block = raw[raw.index(start_marker) : raw.index(end_marker)]
    assert "[ -f /data/backup/sharehouse_snapshot.db ] && [ ! -f /data/sharehouse.db ]" in block
    assert "rm -f /data/sharehouse.db-wal /data/sharehouse.db-shm" in block
    assert "[ -f /data/backup/vault_snapshot.db ] && [ ! -f /data/vault.db ]" in block
    assert "rm -f /data/vault.db-wal /data/vault.db-shm" in block
    return "set -euo pipefail\n" + _adapt_container_script(block, data_dir)


# ---------------------------------------------------------------------------
# 1. Standalone Mode & HA Long-Lived Access Token (LLAT) Fallback Tests
# ---------------------------------------------------------------------------


def test_standalone_options_defaults_and_haos_mode_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for env_key in (
        "STANDALONE_MODE",
        "SHAREHOUSE_STANDALONE_MODE",
        "SHAREHOUSE_EXTERNAL_PORTAL_ENABLED",
        "SUPERVISOR_TOKEN",
        "HA_URL",
        "SHAREHOUSE_HA_URL",
        "HA_LONG_LIVED_TOKEN",
        "SHAREHOUSE_HA_LONG_LIVED_TOKEN",
    ):
        monkeypatch.delenv(env_key, raising=False)

    # Simulate init.sh default runtime-options.json (external_portal_enabled=false)
    opts_file = tmp_path / "runtime-options.json"
    opts_file.write_text(
        json.dumps(
            {
                "log_level": "info",
                "default_currency": "AUD",
                "timezone": "Australia/Brisbane",
                "mqtt_discovery_enabled": True,
                "external_portal_enabled": False,
            }
        ),
        encoding="utf-8",
    )

    # Default (STANDALONE_MODE unset): HAOS Supervisor behaviour 100% unchanged
    default_opts = load_runtime_options(options_file=opts_file)
    assert default_opts.standalone_mode is False
    assert default_opts.external_portal_enabled is False
    assert default_opts.ha_auth_api_enabled is True
    assert default_opts.ingress_allowed_ips == frozenset({"172.30.32.2"})
    assert default_opts.ha_url is None
    assert default_opts.ha_long_lived_token is None

    # Explicit STANDALONE_MODE=false: identical to unset
    monkeypatch.setenv("STANDALONE_MODE", "false")
    explicit_false = load_runtime_options(options_file=opts_file)
    assert explicit_false.standalone_mode is False
    assert explicit_false.external_portal_enabled is False

    # STANDALONE_MODE=true enables :8098 portal by default even when runtime-options.json has false
    monkeypatch.setenv("STANDALONE_MODE", "true")
    monkeypatch.setenv("HA_URL", "http://homeassistant.local:8123/")
    monkeypatch.setenv("HA_LONG_LIVED_TOKEN", "llat_test_token_abc123")
    standalone_opts = load_runtime_options(options_file=opts_file)
    assert standalone_opts.standalone_mode is True
    assert standalone_opts.external_portal_enabled is True
    assert standalone_opts.ha_auth_api_enabled is False
    assert standalone_opts.supervisor_token is None
    assert standalone_opts.ha_url == "http://homeassistant.local:8123"
    assert standalone_opts.ha_long_lived_token == "llat_test_token_abc123"

    # Blank HA_URL / HA_LONG_LIVED_TOKEN normalise cleanly to None
    monkeypatch.setenv("HA_URL", "   ")
    monkeypatch.setenv("HA_LONG_LIVED_TOKEN", "")
    blank_opts = load_runtime_options(options_file=opts_file)
    assert blank_opts.ha_url is None
    assert blank_opts.ha_long_lived_token is None

    # Direct RuntimeOptions(standalone_mode=True) also enables external_portal_enabled
    direct_opts = RuntimeOptions(standalone_mode=True, data_dir=tmp_path / "direct")
    assert direct_opts.external_portal_enabled is True
    assert direct_opts.ha_auth_api_enabled is False


@pytest.mark.asyncio
async def test_standalone_boots_without_supervisor_and_default_preserves_ingress_fail_closed(
    tmp_path: Path,
) -> None:
    # 1. Standalone mode: zero Supervisor token, skips :8099, activates :8098 portal
    standalone_data = tmp_path / "standalone_data"
    standalone_opts = RuntimeOptions(
        standalone_mode=True,
        data_dir=standalone_data,
        database_url=f"sqlite:///{standalone_data / 'sharehouse.db'}",
        vault_db_path=standalone_data / "vault.db",
        master_key_path=standalone_data / ".master.key",
        attachments_dir=standalone_data / "attachments",
        backup_dir=standalone_data / "backup",
        bank_imports_dir=tmp_path / "share" / "bank_imports",
        vendor_templates_dir=tmp_path / "config" / "vendor_templates",
        static_dir=tmp_path / "static",
        supervisor_token=None,
    )
    registry, auth_cache, rate_limiter = build_shared_runtime(standalone_opts)
    try:
        specs = build_listener_specs(
            standalone_opts,
            registry=registry,
            auth_cache=auth_cache,
            rate_limiter=rate_limiter,
        )
        assert [(name, port) for name, port, _ in specs] == [("portal", 8098)]
        portal_app = specs[0][2]

        # Seed a resident with Argon2id password to verify end-to-end :8098 login without HAOS
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with registry.db.raw_connection() as conn, begin_immediate(conn):
            conn.execute(
                """
                INSERT INTO house_settings (house_id, house_name, created_at, updated_at)
                VALUES ('default', 'Standalone House', ?, ?);
                """,
                (now_iso, now_iso),
            )
            conn.execute(
                """
                INSERT INTO residents (
                    id, house_id, display_name, full_name, email, role, is_active,
                    password_hash, created_at, updated_at
                ) VALUES (
                    'res_standalone_admin', 'default', 'Alex', 'Alex Admin',
                    'alex@example.com', 'admin', 1, ?, ?, ?
                );
                """,
                (hash_password("StandaloneStrongPass123!"), now_iso, now_iso),
            )

        # Execute registered startup & shutdown hooks (APScheduler + MQTT) without Supervisor
        for hook in registry.extra.get("startup_hooks", []):
            res = hook()
            if hasattr(res, "__await__"):
                await res

        async with _asgi_client(portal_app, client_ip="203.0.113.42", scheme="https") as client:
            r_health = await client.get("/api/health")
            assert r_health.status_code == 200
            assert r_health.json() == {"status": "ok"}

            r_health_v1 = await client.get("/api/v1/health")
            assert r_health_v1.status_code == 200

            # Forged Ingress headers must still be stripped on :8098 in standalone mode
            r_spoof = await client.get(
                "/api/v1/auth/me",
                headers={"X-Remote-User-Id": "ha-owner-1"},
            )
            assert r_spoof.status_code == 401
            assert "default-src 'self'" in r_spoof.headers["content-security-policy"]

            # Real Argon2id portal login succeeds with zero Supervisor involvement
            r_login = await client.post(
                "/api/v1/auth/login",
                json={
                    "auth_method": "password",
                    "email": "alex@example.com",
                    "password": "StandaloneStrongPass123!",
                },
            )
            assert r_login.status_code == 200
            assert r_login.json()["resident_id"] == "res_standalone_admin"
            assert r_login.json()["role"] == "admin"

            r_me = await client.get("/api/v1/auth/me")
            assert r_me.status_code == 200
            assert r_me.json()["display_name"] == "Alex"

        for hook in registry.extra.get("shutdown_hooks", []):
            res = hook()
            if hasattr(res, "__await__"):
                await res

        # Guard: standalone mode with no listeners enabled fails fast
        no_listener_opts = standalone_opts.model_copy(
            update={"external_portal_enabled": False, "core_integration_enabled": False}
        )
        with pytest.raises(RuntimeError, match="No HTTP listeners enabled"):
            build_listener_specs(
                no_listener_opts,
                registry=registry,
                auth_cache=auth_cache,
                rate_limiter=rate_limiter,
            )
    finally:
        registry.db.close()
        registry.vault.checkpoint_truncate()

    # 2. Default HAOS mode: :8099 active with fail-closed 172.30.32.2 allowlist, :8098 off
    haos_data = tmp_path / "haos_data"
    haos_opts = RuntimeOptions(
        data_dir=haos_data,
        database_url=f"sqlite:///{haos_data / 'sharehouse.db'}",
        vault_db_path=haos_data / "vault.db",
        master_key_path=haos_data / ".master.key",
        attachments_dir=haos_data / "attachments",
        backup_dir=haos_data / "backup",
        supervisor_token="test-supervisor-token-default",
    )
    haos_reg, haos_cache, haos_limiter = build_shared_runtime(haos_opts)
    try:
        haos_specs = build_listener_specs(
            haos_opts,
            registry=haos_reg,
            auth_cache=haos_cache,
            rate_limiter=haos_limiter,
        )
        assert [(name, port) for name, port, _ in haos_specs] == [("ingress", 8099)]
        ingress_app = haos_specs[0][2]

        async with _asgi_client(ingress_app, client_ip="127.0.0.1", scheme="http") as bad_ip:
            r_denied = await bad_ip.get("/api/health")
            assert r_denied.status_code == 403
            assert r_denied.json()["error_code"] == "ingress_ip_rejected"

        async with _asgi_client(ingress_app, client_ip="172.30.32.2", scheme="http") as sup_ip:
            assert (await sup_ip.get("/api/health")).status_code == 200
            r_no_hdr = await sup_ip.get("/api/v1/auth/me")
            assert r_no_hdr.status_code == 401
            assert r_no_hdr.json()["error_code"] == "missing_user_id"
    finally:
        haos_reg.db.close()
        haos_reg.vault.checkpoint_truncate()


@pytest.mark.asyncio
async def test_standalone_serve_all_binds_portal_tcp_and_drains_cleanly(tmp_path: Path) -> None:
    """Verify serve_all() boots a live HTTP server on portal_port in standalone mode."""
    port = _free_loopback_port()
    data_dir = tmp_path / "live_standalone"
    opts = RuntimeOptions(
        standalone_mode=True,
        portal_port=port,
        data_dir=data_dir,
        database_url=f"sqlite:///{data_dir / 'sharehouse.db'}",
        vault_db_path=data_dir / "vault.db",
        master_key_path=data_dir / ".master.key",
        attachments_dir=data_dir / "attachments",
        backup_dir=data_dir / "backup",
        bank_imports_dir=tmp_path / "share" / "bank_imports",
        vendor_templates_dir=tmp_path / "config" / "vendor_templates",
        static_dir=tmp_path / "static",
        mqtt_discovery_enabled=False,
        supervisor_token=None,
    )

    task = asyncio.create_task(serve_all(opts, host="127.0.0.1"))
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            healthy = False
            for _ in range(40):
                try:
                    resp = await client.get(f"http://127.0.0.1:{port}/api/health")
                    if resp.status_code == 200 and resp.json() == {"status": "ok"}:
                        healthy = True
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.05)
            assert healthy, "Standalone portal listener did not become healthy"
    finally:
        os.kill(os.getpid(), 2)  # SIGINT to trigger serve_all graceful drain + WAL checkpoint
        await asyncio.wait_for(task, timeout=10.0)

    wal_path = data_dir / "sharehouse.db-wal"
    assert not wal_path.exists() or wal_path.stat().st_size == 0


@pytest.mark.asyncio
async def test_ha_core_client_llat_fallback_rest_ws_and_supervisor_precedence(
    tmp_path: Path,
) -> None:
    # 1. Disconnected standalone (no SUPERVISOR_TOKEN, no HA_URL/LLAT)
    disconnected_opts = RuntimeOptions(
        standalone_mode=True,
        data_dir=tmp_path / "disc",
        supervisor_token=None,
        ha_url=None,
        ha_long_lived_token=None,
    )
    disc_client = HaCoreClient(disconnected_opts)
    assert disc_client.uses_llat_fallback is False
    assert disc_client.auth_token is None
    assert await disc_client.fire_event("sharehouse_bill_due", {"bill_id": "b1"}) is None
    assert await disc_client.get_mqtt_service_config() is None
    with pytest.raises(RuntimeError, match="HA_LONG_LIVED_TOKEN"):
        await disc_client.call_ws({"type": "config/auth/list"})
    with pytest.raises(TransientStateWriteForbiddenError):
        await disc_client.request_rest("POST", "/core/api/states/sensor.x", json_body={"state": 1})

    # 2. Standalone HA Container LLAT mode (SUPERVISOR_TOKEN absent, HA_URL + HA_LONG_LIVED_TOKEN set)
    captured_requests: list[tuple[str, str, str]] = []

    def _llat_transport(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            (request.method, str(request.url), request.headers.get("authorization", ""))
        )
        if request.url.path == "/api/states/person.alice":
            return httpx.Response(200, json={"entity_id": "person.alice", "state": "home"})
        return httpx.Response(200, json={"ok": True})

    llat_opts = RuntimeOptions(
        standalone_mode=True,
        data_dir=tmp_path / "llat",
        supervisor_token=None,
        ha_url="https://ha.container.test:8123/",
        ha_long_lived_token="llat_long_lived_secret_999",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_llat_transport)) as http_client:
        llat_client = HaCoreClient(llat_opts, http_client=http_client)
        assert llat_client.uses_llat_fallback is True
        assert llat_client.base_url == "https://ha.container.test:8123"
        assert llat_client.ws_url == "wss://ha.container.test:8123/api/websocket"

        await llat_client.fire_event("sharehouse_bill_due", {"bill_id": "b_llat"})
        state = await llat_client.get_entity_state("person.alice")
        assert state == {"entity_id": "person.alice", "state": "home"}
        await llat_client.todo_add_item("todo.house_supplies", "Dishwashing Tablets")

        # Supervisor-only endpoints must be skipped cleanly with zero HTTP calls
        assert await llat_client.get_mqtt_service_config() is None
        assert await llat_client.announce_discovery({"host": "sharehouse"}) is None

        # Transient state writes remain strictly forbidden in LLAT mode
        with pytest.raises(TransientStateWriteForbiddenError):
            await llat_client.request_rest(
                "POST", "/api/states/sensor.illegal", json_body={"state": "bad"}
            )
        with pytest.raises(TransientStateWriteForbiddenError):
            await llat_client.request_rest(
                "POST", "/core/api/states/sensor.illegal", json_body={"state": "bad"}
            )

    assert captured_requests == [
        (
            "POST",
            "https://ha.container.test:8123/api/events/sharehouse_bill_due",
            "Bearer llat_long_lived_secret_999",
        ),
        (
            "GET",
            "https://ha.container.test:8123/api/states/person.alice",
            "Bearer llat_long_lived_secret_999",
        ),
        (
            "POST",
            "https://ha.container.test:8123/api/services/todo/add_item",
            "Bearer llat_long_lived_secret_999",
        ),
    ]

    # Live WebSocket LLAT handshake verification against a local loopback WS server
    ws_seen: dict[str, Any] = {}

    async def _ws_handler(websocket: Any) -> None:
        ws_seen["path"] = websocket.request.path
        await websocket.send(json.dumps({"type": "auth_required"}))
        auth_msg = json.loads(await websocket.recv())
        ws_seen["auth_msg"] = auth_msg
        await websocket.send(json.dumps({"type": "auth_ok"}))
        cmd_msg = json.loads(await websocket.recv())
        ws_seen["cmd_msg"] = cmd_msg
        await websocket.send(
            json.dumps({"id": cmd_msg["id"], "type": "result", "success": True, "result": []})
        )

    async with websockets.serve(_ws_handler, "127.0.0.1", 0) as ws_server:
        ws_port = ws_server.sockets[0].getsockname()[1]
        ws_opts = RuntimeOptions(
            standalone_mode=True,
            data_dir=tmp_path / "llat_ws",
            supervisor_token=None,
            ha_url=f"http://127.0.0.1:{ws_port}",
            ha_long_lived_token="llat_ws_token_777",
        )
        ws_client = HaCoreClient(ws_opts)
        assert ws_client.ws_url == f"ws://127.0.0.1:{ws_port}/api/websocket"
        users = await ws_client.get_config_auth_list()
        assert users == []

    assert ws_seen["path"] == "/api/websocket"
    assert ws_seen["auth_msg"] == {"type": "auth", "access_token": "llat_ws_token_777"}
    assert ws_seen["cmd_msg"]["type"] == "config/auth/list"

    # 3. Supervisor precedence: SUPERVISOR_TOKEN always takes priority over HA_URL/LLAT
    sup_calls: list[tuple[str, str]] = []

    def _sup_transport(request: httpx.Request) -> httpx.Response:
        sup_calls.append((str(request.url), request.headers.get("authorization", "")))
        return httpx.Response(200, json={"ok": True})

    sup_opts = RuntimeOptions(
        data_dir=tmp_path / "sup_prec",
        supervisor_url="http://supervisor",
        supervisor_token="sup_primary_token_111",
        ha_url="https://ha.container.test:8123",
        ha_long_lived_token="llat_unused_222",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_sup_transport)) as sup_http:
        sup_client = HaCoreClient(sup_opts, http_client=sup_http)
        assert sup_client.uses_llat_fallback is False
        assert sup_client.ws_url == "ws://supervisor/core/websocket"
        await sup_client.fire_event("sharehouse_bill_due", {"bill_id": "b_sup"})

    assert sup_calls == [
        ("http://supervisor/core/api/events/sharehouse_bill_due", "Bearer sup_primary_token_111")
    ]


def test_docker_compose_standalone_and_env_example_contracts() -> None:
    assert DOCKER_COMPOSE_STANDALONE.is_file()
    assert ENV_STANDALONE_EXAMPLE.is_file()

    compose_raw = DOCKER_COMPOSE_STANDALONE.read_text(encoding="utf-8")
    env_raw = ENV_STANDALONE_EXAMPLE.read_text(encoding="utf-8")
    for forbidden_marker in ("TODO", "TBD", "FIXME"):
        assert forbidden_marker not in compose_raw
        assert forbidden_marker not in env_raw

    compose = yaml.safe_load(compose_raw)
    svc = compose["services"]["sharehouse"]
    assert svc["user"] == "1000:1000"
    assert svc["mem_limit"] == "512m"
    assert "ALL" in svc["cap_drop"]
    assert "no-new-privileges:true" in svc["security_opt"]
    assert any("/tmp:" in entry and "size=64m" in entry for entry in svc["tmpfs"])
    assert any(entry.endswith(":/data") for entry in svc["volumes"])
    assert any(entry.endswith(":/share") for entry in svc["volumes"])
    assert any(":8098" in str(p) for p in svc["ports"])
    assert svc["environment"]["STANDALONE_MODE"] == "true"
    hc_joined = " ".join(svc["healthcheck"]["test"])
    assert "8098/api/health" in hc_joined

    # Ensure .env.standalone.example has zero hardcoded secrets
    env_lines = {
        line.split("=", 1)[0].strip(): line.split("=", 1)[1].strip()
        for line in env_raw.splitlines()
        if line.strip() and not line.strip().startswith("#") and "=" in line
    }
    assert env_lines["STANDALONE_MODE"] == "true"
    assert env_lines["HA_URL"] == ""
    assert env_lines["HA_LONG_LIVED_TOKEN"] == ""


# ---------------------------------------------------------------------------
# 2. Cold Backup & Restore Drill (v1.0 backup: cold — Key Mode 1 & Key Mode 2)
# ---------------------------------------------------------------------------


def test_cold_backup_and_restore_drill_keyfile_and_passphrase_kek(tmp_path: Path) -> None:
    src_data = tmp_path / "live_data"
    src_data.mkdir(parents=True, exist_ok=True)
    attachments_dir = src_data / "attachments"
    attachments_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = src_data / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "ephemeral.tmp").write_bytes(b"excluded-cache-bytes")
    attachment_payload = b"%PDF-1.4\n%synthetic-bill-attachment\n"
    (attachments_dir / "origin_bill_001.pdf").write_bytes(attachment_payload)

    db_path = src_data / "sharehouse.db"
    vault_path = src_data / "vault.db"
    key_path = src_data / ".master.key"

    db = DatabaseManager(f"sqlite:///{db_path}")
    db.bootstrap_schema()
    vault = SecretVault(vault_db_path=vault_path, master_key_path=key_path)
    vault.initialize()
    audit = AuditLogger(vault)

    seeded = _seed_household_with_ledger_and_audit(db, audit, vault, bill_count=15)

    # Confirm active WAL frames exist while a writer connection is held open
    hold_conn = db.open_raw_connection()
    try:
        with begin_immediate(hold_conn):
            audit.log_event(
                hold_conn,
                actor_ha_user_id="ha-owner-1",
                actor_resident_id="res_alice",
                actor_display_name="Alice",
                auth_channel="ingress",
                action="system.backup_drill_pre_checkpoint",
                entity_type="system",
                entity_id="cold_drill",
                diff={"phase": "pre_checkpoint"},
                in_existing_transaction=True,
            )
        wal_file = src_data / "sharehouse.db-wal"
        assert wal_file.exists() and wal_file.stat().st_size > 0
    finally:
        hold_conn.close()

    # Graceful shutdown cold-backup sequence: PRAGMA wal_checkpoint(TRUNCATE)
    t0 = time.perf_counter()
    db.close()
    vault.checkpoint_truncate()
    checkpoint_elapsed = time.perf_counter() - t0
    assert checkpoint_elapsed < 5.0

    for wal_candidate in (src_data / "sharehouse.db-wal", src_data / "vault.db-wal"):
        assert not wal_candidate.exists() or wal_candidate.stat().st_size == 0

    # Archive /data excluding cache/* and tmp/* (mirroring specs/config.yaml backup_exclude)
    archive_path = tmp_path / "cold_backup.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tar:
        for item in sorted(src_data.rglob("*")):
            rel = item.relative_to(src_data)
            if rel.parts and rel.parts[0] in {"cache", "tmp"}:
                continue
            tar.add(item, arcname=str(rel))

    # Restore into a brand-new clean volume (Key Mode 1: keyfile)
    restored_dir = tmp_path / "restored_keyfile"
    restored_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as tar:
        tar.extractall(restored_dir, filter="data")

    assert not (restored_dir / "cache").exists()
    assert (restored_dir / "attachments" / "origin_bill_001.pdf").read_bytes() == attachment_payload

    restored_db = DatabaseManager(f"sqlite:///{restored_dir / 'sharehouse.db'}")
    restored_vault = SecretVault(
        vault_db_path=restored_dir / "vault.db",
        master_key_path=restored_dir / ".master.key",
    )
    restored_vault.initialize()
    restored_audit = AuditLogger(restored_vault)

    assert restored_db.integrity_check() == "ok"
    assert restored_db.foreign_key_check() == []
    with sqlite3.connect(str(restored_dir / "vault.db")) as vconn:
        assert vconn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"

    with restored_db.raw_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM bills;").fetchone()[0] == seeded["bill_count"]
        assert (
            conn.execute("SELECT COUNT(*) FROM journal_entries;").fetchone()[0]
            == seeded["journal_count"]
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM ledger_lines;").fetchone()[0]
            == seeded["ledger_line_count"]
        )
        expected_audit_rows = seeded["audit_count"] + 1
        assert (
            conn.execute("SELECT COUNT(*) FROM audit_events;").fetchone()[0] == expected_audit_rows
        )
        verify = restored_audit.verify_chain(conn)
        assert verify.valid is True
        assert verify.checked_rows == expected_audit_rows
        assert verify.first_broken_id is None

    assert restored_vault.get_secret_plaintext(seeded["secret_id"]) == seeded["secret_plaintext"]

    # Now switch restored vault to Key Mode 2 (passphrase_kek) and verify cold backup & restore
    passphrase = "ColdBackupPassphraseMode2!"
    restored_vault.enable_passphrase_kek(passphrase)
    assert not (restored_dir / ".master.key").exists()
    mode2_secret = restored_vault.create_secret(
        category="email_imap",
        label="House Mailbox Password",
        plaintext_value="imap_mode2_secret_value_42",
    )
    with restored_db.raw_connection() as conn:
        restored_audit.log_event(
            conn,
            actor_ha_user_id="ha-owner-1",
            actor_resident_id="res_alice",
            actor_display_name="Alice",
            auth_channel="ingress",
            action="vault.key_mode_changed",
            entity_type="vault",
            entity_id="vault",
            diff={"key_mode": "passphrase_kek"},
        )
    restored_db.close()
    restored_vault.checkpoint_truncate()

    archive_mode2 = tmp_path / "cold_backup_mode2.tar.gz"
    with tarfile.open(archive_mode2, "w:gz") as tar:
        for item in sorted(restored_dir.rglob("*")):
            tar.add(item, arcname=str(item.relative_to(restored_dir)))

    restored_m2_dir = tmp_path / "restored_mode2"
    restored_m2_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_mode2, "r:gz") as tar:
        tar.extractall(restored_m2_dir, filter="data")

    m2_db = DatabaseManager(f"sqlite:///{restored_m2_dir / 'sharehouse.db'}")
    m2_vault = SecretVault(
        vault_db_path=restored_m2_dir / "vault.db",
        master_key_path=restored_m2_dir / ".master.key",
    )
    m2_vault.initialize()
    assert m2_vault.key_mode == "passphrase_kek"
    assert m2_vault.is_locked is True

    with pytest.raises(VaultAuthError):
        m2_vault.unlock("WrongPassphrase123!")

    m2_vault.unlock(passphrase)
    assert m2_vault.is_locked is False
    assert m2_vault.get_secret_plaintext(seeded["secret_id"]) == seeded["secret_plaintext"]
    assert m2_vault.get_secret_plaintext(mode2_secret.id) == "imap_mode2_secret_value_42"

    m2_audit = AuditLogger(m2_vault)
    assert m2_db.integrity_check() == "ok"
    with m2_db.raw_connection() as conn:
        verify_m2 = m2_audit.verify_chain(conn)
        assert verify_m2.valid is True
        assert verify_m2.checked_rows == seeded["audit_count"] + 2
        assert verify_m2.first_broken_id is None
    m2_db.close()
    m2_vault.checkpoint_truncate()


# ---------------------------------------------------------------------------
# 3. Hot Backup VACUUM INTO Drill (backup-pre.sh / backup-post.sh + init.sh)
# ---------------------------------------------------------------------------


def test_hot_backup_vacuum_into_concurrent_writes_and_init_stale_wal_guard(
    tmp_path: Path,
) -> None:
    assert shutil.which("sqlite3") is not None, "sqlite3 CLI is required for hot backup drill"
    assert BACKUP_PRE_SH.is_file()
    assert BACKUP_POST_SH.is_file()
    assert INIT_SH.is_file()

    live_data = tmp_path / "live_hot_data"
    live_data.mkdir(parents=True, exist_ok=True)
    db_path = live_data / "sharehouse.db"
    vault_path = live_data / "vault.db"
    key_path = live_data / ".master.key"

    db = DatabaseManager(f"sqlite:///{db_path}")
    db.bootstrap_schema()
    vault = SecretVault(vault_db_path=vault_path, master_key_path=key_path)
    vault.initialize()
    audit = AuditLogger(vault)
    seeded = _seed_household_with_ledger_and_audit(db, audit, vault, bill_count=10)

    # Start concurrent writer thread continuously appending bills + HMAC audit events
    stop_writer = threading.Event()
    writer_started = threading.Event()
    writer_errors: list[Exception] = []
    writes_completed = {"count": 0}

    def _concurrent_writer() -> None:
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = db.open_raw_connection()
        try:
            idx = 0
            while not stop_writer.is_set() and idx < 250:
                idx += 1
                with begin_immediate(conn):
                    bill_id = f"bill_conc_{idx:04d}"
                    conn.execute(
                        """
                        INSERT INTO bills (
                            id, house_id, vendor_name, category, currency,
                            issue_date, due_date, period_start, period_end,
                            new_charges_cents, previous_balance_cents, payments_received_cents,
                            adjustments_credits_cents, tax_cents, total_amount_due_cents,
                            extraction_tier, confidence_score, validation_status, status,
                            created_at, updated_at
                        ) VALUES (
                            ?, 'default', 'Sydney Water', 'water', 'AUD',
                            '2026-04-15', '2026-05-06', '2026-01-14', '2026-04-13',
                            8500, 0, 0, 0, 0, 8500,
                            'template', 0.99, 'PASS', 'NEEDS_REVIEW',
                            ?, ?
                        );
                        """,
                        (bill_id, now_iso, now_iso),
                    )
                    audit.log_event(
                        conn,
                        actor_ha_user_id="ha-owner-1",
                        actor_resident_id="res_alice",
                        actor_display_name="Alice",
                        auth_channel="ingress",
                        action="bill.ingested",
                        entity_type="bill",
                        entity_id=bill_id,
                        diff={"concurrent_seq": idx},
                        in_existing_transaction=True,
                    )
                writes_completed["count"] = idx
                if idx >= 5:
                    writer_started.set()
                time.sleep(0.01)
        except Exception as exc:  # pragma: no cover - asserted empty below
            writer_errors.append(exc)
            writer_started.set()
        finally:
            conn.close()

    writer_thread = threading.Thread(target=_concurrent_writer, daemon=True)
    writer_thread.start()
    assert writer_started.wait(timeout=5.0), "Concurrent writer thread did not start in time"

    try:
        # Execute the real backup-pre.sh VACUUM INTO logic under active concurrent writes
        pre_script = _adapt_container_script(BACKUP_PRE_SH.read_text(encoding="utf-8"), live_data)
        assert "VACUUM INTO" in pre_script
        assert "PRAGMA busy_timeout=5000" in pre_script
        subprocess.run(["bash", "-c", pre_script], check=True)
    finally:
        stop_writer.set()
        writer_thread.join(timeout=5.0)

    assert writer_errors == [], f"Concurrent writer failed during VACUUM INTO: {writer_errors}"
    assert writes_completed["count"] >= 5

    snap_main = live_data / "backup" / "sharehouse_snapshot.db"
    snap_vault = live_data / "backup" / "vault_snapshot.db"
    assert snap_main.is_file()
    assert snap_vault.is_file()
    assert stat.S_IMODE(snap_main.stat().st_mode) == 0o600
    assert stat.S_IMODE(snap_vault.stat().st_mode) == 0o600

    # Copy ONLY the hot-backup payload (snapshots + .master.key; excluding live *.db / -wal / -shm)
    restore_data = tmp_path / "restored_hot_data"
    (restore_data / "backup").mkdir(parents=True, exist_ok=True)
    shutil.copy2(snap_main, restore_data / "backup" / "sharehouse_snapshot.db")
    shutil.copy2(snap_vault, restore_data / "backup" / "vault_snapshot.db")
    shutil.copy2(key_path, restore_data / ".master.key")

    # Run the real backup-post.sh cleanup on live_data and verify snapshots are removed
    post_script = _adapt_container_script(BACKUP_POST_SH.read_text(encoding="utf-8"), live_data)
    subprocess.run(["bash", "-c", post_script], check=True)
    assert not snap_main.exists()
    assert not snap_vault.exists()
    assert db.integrity_check() == "ok"
    db.close()
    vault.checkpoint_truncate()

    # Stale WAL Poisoning Test: plant mismatched stale -wal/-shm beside restored snapshots
    (restore_data / "sharehouse.db-wal").write_bytes(b"POISONED-STALE-WAL-FRAMES" * 128)
    (restore_data / "sharehouse.db-shm").write_bytes(b"POISONED-STALE-SHM-HEADER" * 64)
    (restore_data / "vault.db-wal").write_bytes(b"POISONED-VAULT-WAL" * 128)
    (restore_data / "vault.db-shm").write_bytes(b"POISONED-VAULT-SHM" * 64)
    assert not (restore_data / "sharehouse.db").exists()
    assert not (restore_data / "vault.db").exists()

    # Execute the actual init.sh Snapshot-Restore Guard section
    guard_script = _extract_init_snapshot_guard_script(restore_data)
    subprocess.run(["bash", "-c", guard_script], check=True)

    # Stale -wal/-shm must be deleted and snapshots promoted to live 0600 DB files
    assert not (restore_data / "sharehouse.db-wal").exists()
    assert not (restore_data / "sharehouse.db-shm").exists()
    assert not (restore_data / "vault.db-wal").exists()
    assert not (restore_data / "vault.db-shm").exists()
    assert not (restore_data / "backup" / "sharehouse_snapshot.db").exists()
    assert not (restore_data / "backup" / "vault_snapshot.db").exists()
    assert (restore_data / "sharehouse.db").is_file()
    assert (restore_data / "vault.db").is_file()
    assert stat.S_IMODE((restore_data / "sharehouse.db").stat().st_mode) == 0o600
    assert stat.S_IMODE((restore_data / "vault.db").stat().st_mode) == 0o600

    # Verify restored DB passes integrity, foreign keys, vault decryption, and full HMAC audit chain
    restored_db = DatabaseManager(f"sqlite:///{restore_data / 'sharehouse.db'}")
    restored_vault = SecretVault(
        vault_db_path=restore_data / "vault.db",
        master_key_path=restore_data / ".master.key",
    )
    restored_vault.initialize()
    restored_audit = AuditLogger(restored_vault)

    assert restored_db.integrity_check() == "ok"
    assert restored_db.foreign_key_check() == []
    assert restored_vault.get_secret_plaintext(seeded["secret_id"]) == seeded["secret_plaintext"]

    with restored_db.raw_connection() as conn:
        bill_total = conn.execute("SELECT COUNT(*) FROM bills;").fetchone()[0]
        assert bill_total >= seeded["bill_count"] + 5
        verify = restored_audit.verify_chain(conn)
        assert verify.valid is True
        assert verify.checked_rows == bill_total
        assert verify.first_broken_id is None
    restored_db.close()
    restored_vault.checkpoint_truncate()


def test_init_snapshot_guard_preserves_wal_on_normal_and_crash_boot(tmp_path: Path) -> None:
    """Verify init.sh guard NEVER deletes live -wal/-shm during normal or post-crash boot."""
    assert shutil.which("sqlite3") is not None

    crash_data = tmp_path / "crash_recovery_data"
    crash_data.mkdir(parents=True, exist_ok=True)
    (crash_data / "backup").mkdir(parents=True, exist_ok=True)

    db_path = crash_data / "sharehouse.db"
    vault_path = crash_data / "vault.db"
    key_path = crash_data / ".master.key"

    db = DatabaseManager(f"sqlite:///{db_path}")
    db.bootstrap_schema()
    vault = SecretVault(vault_db_path=vault_path, master_key_path=key_path)
    vault.initialize()
    audit = AuditLogger(vault)
    seeded = _seed_household_with_ledger_and_audit(db, audit, vault, bill_count=4)

    # Checkpoint clean baseline, then write new committed transactions strictly into -wal
    # while holding a reader open so SQLite keeps the WAL uncheckpointed (simulating SIGKILL).
    db.checkpoint_truncate()
    reader_hold = db.open_raw_connection()
    writer_conn = db.open_raw_connection()
    try:
        reader_hold.execute("BEGIN;")
        reader_hold.execute("SELECT COUNT(*) FROM audit_events;").fetchone()

        writer_conn.execute("PRAGMA wal_autocheckpoint = 0;")
        for seq in range(1, 6):
            audit.log_event(
                writer_conn,
                actor_ha_user_id="ha-owner-1",
                actor_resident_id="res_alice",
                actor_display_name="Alice",
                auth_channel="ingress",
                action="system.wal_crash_tx",
                entity_type="system",
                entity_id=f"tx_{seq}",
                diff={"seq": seq},
            )
        wal_path = crash_data / "sharehouse.db-wal"
        assert wal_path.exists()
        wal_size_before = wal_path.stat().st_size
        assert wal_size_before > 0

        # Case A: Normal / crash boot (no snapshot present) -> live WAL must be preserved!
        guard_script = _extract_init_snapshot_guard_script(crash_data)
        subprocess.run(["bash", "-c", guard_script], check=True)
        assert wal_path.exists()
        assert wal_path.stat().st_size == wal_size_before

        # Case B: Leftover snapshot exists alongside live sharehouse.db -> guard must NOT overwrite!
        (crash_data / "backup" / "sharehouse_snapshot.db").write_bytes(
            b"not-used-while-live-exists"
        )
        subprocess.run(["bash", "-c", guard_script], check=True)
        assert wal_path.exists()
        assert (crash_data / "backup" / "sharehouse_snapshot.db").exists()
    finally:
        reader_hold.rollback()
        reader_hold.close()
        writer_conn.close()

    # Re-open DB and confirm every WAL-only committed transaction survived intact
    recovered_db = DatabaseManager(f"sqlite:///{db_path}")
    assert recovered_db.integrity_check() == "ok"
    assert recovered_db.foreign_key_check() == []
    with recovered_db.raw_connection() as conn:
        verify = audit.verify_chain(conn)
        assert verify.valid is True
        assert verify.checked_rows == seeded["audit_count"] + 5
        assert verify.first_broken_id is None
    recovered_db.close()
    vault.checkpoint_truncate()


# ---------------------------------------------------------------------------
# 4. Soak / Hardware Benchmark Script Smoke Verification
# ---------------------------------------------------------------------------


def test_soak_benchmark_script_json_output_and_thresholds() -> None:
    script_path = ROOT / "scripts" / "soak_benchmark.py"
    assert script_path.is_file()

    proc = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--profile",
            "ha-green",
            "--pdf-runs",
            "2",
            "--sqlite-writes",
            "25",
            "--json",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    report = json.loads(proc.stdout)
    assert report["all_passed"] is True
    assert report["idle_rss"]["passed"] is True
    assert report["idle_rss"]["idle_rss_mb"] <= 120.0
    assert report["ocr_3page_tesseract"]["passed"] is True
    assert report["ocr_3page_tesseract"]["pages_processed"] == 3
    assert report["ocr_3page_tesseract"]["combined_peak_rss_mb"] <= 300.0
    assert report["ocr_3page_tesseract"]["data_dir_scratch_files"] == 0
    assert report["reportlab_pdf"]["passed"] is True
    assert report["reportlab_pdf"]["median_ms"] < 300.0
    assert report["sqlite_wal"]["passed"] is True
    assert report["sqlite_wal"]["integrity_check"] == "ok"
    assert report["sqlite_wal"]["audit_chain_valid"] is True
    assert report["sqlite_wal"]["wal_size_after_checkpoint_bytes"] == 0
