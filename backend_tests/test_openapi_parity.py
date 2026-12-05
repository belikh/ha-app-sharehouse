"""OpenAPI 3.1 route parity & per-listener isolation verification across :8099, :8098, :8097."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

OPENAPI_PATH = Path(__file__).resolve().parents[1] / "specs" / "openapi.yaml"

PORTAL_ONLY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/auth/login"),
        ("POST", "/api/v1/auth/passkey/options"),
        ("POST", "/api/v1/auth/magic-link/request"),
        ("POST", "/api/v1/auth/magic-link/verify"),
        ("POST", "/api/v1/auth/logout"),
        ("POST", "/api/v1/banking/mobile-push"),
        ("POST", "/api/v1/webhooks/up-bank"),
        ("POST", "/api/v1/webhooks/banksync"),
        ("POST", "/api/v1/webhooks/redbark"),
        ("POST", "/api/v1/webhooks/cloudflare-email"),
    }
)

INGRESS_ONLY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/v1/auth/bootstrap"),
        ("POST", "/api/v1/vault/unlock"),
    }
)

CORE_ONLY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/integration/bootstrap"),
        ("GET", "/api/v1/integration/energy-backfill"),
        ("POST", "/api/v1/integration/assist-query"),
    }
)

EXPECTED_CORE_13_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v1/health"),
        ("GET", "/api/v1/integration/bootstrap"),
        ("GET", "/api/v1/integration/energy-backfill"),
        ("POST", "/api/v1/integration/assist-query"),
        ("GET", "/api/v1/bills"),
        ("GET", "/api/v1/residents"),
        ("GET", "/api/v1/ledger/balances"),
        ("GET", "/api/v1/chores"),
        ("GET", "/api/v1/chores/occurrences"),
        ("POST", "/api/v1/chores/occurrences/{occurrence_id}/complete"),
        ("GET", "/api/v1/consumables"),
        ("POST", "/api/v1/consumables"),
        ("GET", "/api/v1/calendar/events"),
    }
)


def _load_openapi_operations() -> dict[tuple[str, str], dict[str, Any]]:
    raw = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))
    ops: dict[tuple[str, str], dict[str, Any]] = {}
    http_methods = ("get", "post", "put", "patch", "delete", "options", "head")
    for path, path_item in raw["paths"].items():
        for method in http_methods:
            if method in path_item:
                ops[(method.upper(), path)] = path_item[method]
    return ops


def _extract_security_schemes(op: dict[str, Any]) -> set[str]:
    schemes: set[str] = set()
    for item in op.get("security", []):
        if isinstance(item, dict):
            if not item:
                schemes.add("ANONYMOUS")
            else:
                schemes.update(item.keys())
    return schemes


def _mounted_operations(app: FastAPI) -> set[tuple[str, str]]:
    mounted: set[tuple[str, str]] = set()

    def _walk(routes: list[Any]) -> None:
        for route in routes:
            if isinstance(route, APIRoute) and route.include_in_schema:
                for method in route.methods or set():
                    upper = method.upper()
                    if upper not in {"HEAD", "OPTIONS"}:
                        mounted.add((upper, route.path))
            elif hasattr(route, "original_router"):
                _walk(route.original_router.routes)
            elif hasattr(route, "routes"):
                _walk(route.routes)

    _walk(app.router.routes)
    return mounted


def test_openapi_spec_100_percent_route_parity_and_listener_isolation(runtime_bundle) -> None:
    spec_ops = _load_openapi_operations()
    assert len(spec_ops) == 180

    # Ensure unique operationIds across the entire OpenAPI spec
    op_ids = [op["operationId"] for op in spec_ops.values()]
    assert len(op_ids) == len(set(op_ids))

    ingress_routes = _mounted_operations(runtime_bundle["ingress_app"])
    portal_routes = _mounted_operations(runtime_bundle["portal_app"])
    core_routes = _mounted_operations(runtime_bundle["core_app"])

    # 1. Complete union parity: zero missing, zero undocumented routes
    union_routes = ingress_routes | portal_routes | core_routes
    missing = sorted(set(spec_ops.keys()) - union_routes)
    extra = sorted(union_routes - set(spec_ops.keys()))
    assert missing == [], f"Operations in specs/openapi.yaml missing from FastAPI: {missing}"
    assert extra == [], f"Undocumented FastAPI routes not in specs/openapi.yaml: {extra}"

    # 2. Strict :8097 Core Integration isolation (ONLY /api/v1/health + exact 12 CoreIntegrationBearer ops)
    assert core_routes == EXPECTED_CORE_13_OPERATIONS
    spec_core_bearer = {
        key
        for key, op in spec_ops.items()
        if "CoreIntegrationBearer" in _extract_security_schemes(op)
    }
    assert len(spec_core_bearer) == 12
    assert core_routes == (spec_core_bearer | {("GET", "/api/v1/health")})

    # 3. Strict :8099 Ingress exclusion & coverage
    assert ingress_routes.isdisjoint(PORTAL_ONLY_ROUTES)
    assert ingress_routes.isdisjoint(CORE_ONLY_ROUTES)
    for op_key, op in spec_ops.items():
        schemes = _extract_security_schemes(op)
        if "IngressHeaderAuth" in schemes:
            assert op_key in ingress_routes, f"{op_key} declares IngressHeaderAuth but not on :8099"

    # 4. Strict :8098 Portal exclusion & coverage
    assert portal_routes.isdisjoint(INGRESS_ONLY_ROUTES)
    assert portal_routes.isdisjoint(CORE_ONLY_ROUTES)
    for op_key, op in spec_ops.items():
        schemes = _extract_security_schemes(op)
        if schemes & {
            "PortalCookieAuth",
            "BearerAuth",
            "WebhookHmacAuth",
            "BankSyncWebhookAuth",
            "RedbarkWebhookAuth",
            "CloudflareWebhookAuth",
        }:
            assert op_key in portal_routes, (
                f"{op_key} declares Portal/Webhook auth but not on :8098"
            )


@pytest.mark.asyncio
async def test_live_http_route_isolation_across_listeners(runtime_bundle) -> None:
    ingress_app: FastAPI = runtime_bundle["ingress_app"]
    portal_app: FastAPI = runtime_bundle["portal_app"]
    core_app: FastAPI = runtime_bundle["core_app"]
    vault = runtime_bundle["registry"].vault

    vault.create_secret(
        category="core_integration",
        label="HACS Token",
        plaintext_value="core-token-parity-123456",
        secret_id="core_parity_tok",
    )

    # :8099 rejects :8098-only & :8097-only endpoints with 404
    async with AsyncClient(
        transport=ASGITransport(app=ingress_app, client=("172.30.32.2", 50000)),
        base_url="http://ingress.local",
        headers={"X-Remote-User-Id": "ha-owner-1"},
    ) as ing_client:
        boot_resp = await ing_client.post(
            "/api/v1/auth/bootstrap",
            json={
                "house_name": "Parity House",
                "default_currency": "AUD",
                "timezone": "Australia/Sydney",
                "vacancy_policy": "absorb_by_active",
            },
        )
        assert boot_resp.status_code == 201
        for method, path in sorted(PORTAL_ONLY_ROUTES | CORE_ONLY_ROUTES):
            resp = await ing_client.request(method, path)
            assert resp.status_code == 404, (
                f":8099 unexpectedly exposed {method} {path}: {resp.status_code}"
            )

    # :8098 rejects :8099-only & :8097-only endpoints with 404
    async with AsyncClient(
        transport=ASGITransport(app=portal_app, client=("198.51.100.10", 51000)),
        base_url="https://portal.example",
    ) as por_client:
        for method, path in sorted(INGRESS_ONLY_ROUTES | CORE_ONLY_ROUTES):
            resp = await por_client.request(method, path)
            assert resp.status_code == 404, (
                f":8098 unexpectedly exposed {method} {path}: {resp.status_code}"
            )

    # :8097 rejects all non-13 operations with 404
    async with AsyncClient(
        transport=ASGITransport(app=core_app, client=("172.30.32.1", 52000)),
        base_url="http://core.local",
        headers={"Authorization": "Bearer core-token-parity-123456"},
    ) as core_client:
        for method, path in [
            ("GET", "/api/v1/house"),
            ("GET", "/api/v1/vault"),
            ("GET", "/api/v1/audit/verify"),
            ("GET", "/api/v1/banking/transactions"),
            ("POST", "/api/v1/auth/bootstrap"),
            ("POST", "/api/v1/auth/login"),
            ("GET", "/api/v1/kiosk/summary"),
        ]:
            resp = await core_client.request(method, path)
            assert resp.status_code == 404, (
                f":8097 unexpectedly exposed {method} {path}: {resp.status_code}"
            )
