"""FastAPI per-listener app factories (:8099 Ingress, :8098 Portal, :8097 Core Integration)."""

from __future__ import annotations

import importlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles

from sharehouse import __version__
from sharehouse.api.deps import ApiError, json_error_body
from sharehouse.config import RuntimeOptions, load_runtime_options
from sharehouse.contracts import ServiceRegistry, discover_and_register_services
from sharehouse.db.engine import DatabaseManager
from sharehouse.security.audit import AuditLogger
from sharehouse.security.auth_core import CoreIntegrationAuthMiddleware
from sharehouse.security.auth_ingress import (
    HaCoreAuthCache,
    IngressAuthMiddleware,
    escape_ingress_html_attr,
    validate_ingress_path,
)
from sharehouse.security.auth_portal import (
    PortalIsolationMiddleware,
    TokenBucketRateLimiter,
)
from sharehouse.security.log_scrubber import LogScrubber, install_log_scrubber
from sharehouse.security.rbac import ListenerKind, RbacError
from sharehouse.security.vault import (
    SecretVault,
    VaultAuthError,
    VaultLockedError,
    VaultNotFoundError,
)

logger = logging.getLogger(__name__)

ROUTER_MODULES: tuple[str, ...] = (
    "system",
    "auth",
    "vault",
    "audit",
    "bills",
    "ledger",
    "settlements",
    "house",
    "email",
    "vendors",
    "attachments",
    "banking",
    "webhooks",
    "exports",
    "residents",
    "ops",
    "kiosk",
    "integration",
)

_INGRESS_EXCLUDED_EXACT: frozenset[str] = frozenset(
    {
        "/api/v1/auth/login",
        "/api/v1/auth/passkey/options",
        "/api/v1/auth/magic-link/request",
        "/api/v1/auth/magic-link/verify",
        "/api/v1/auth/logout",
        "/api/v1/banking/mobile-push",
    }
)
_INGRESS_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "/api/v1/webhooks/",
    "/api/v1/integration/",
)

_PORTAL_EXCLUDED_EXACT: frozenset[str] = frozenset(
    {
        "/api/v1/auth/bootstrap",
        "/api/v1/vault/unlock",
    }
)
_PORTAL_EXCLUDED_PREFIXES: tuple[str, ...] = ("/api/v1/integration/",)

# Exact 12 CoreIntegrationBearer operations + GET /api/v1/health on :8097
_CORE_ALLOWED_OPERATIONS: frozenset[tuple[str, str]] = frozenset(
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

_FALLBACK_INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="ingress-path" content="__SH_INGRESS_PATH__" />
  <link rel="manifest" href="./manifest.webmanifest" crossorigin="use-credentials" />
  <title>ShareHouse</title>
</head>
<body>
  <div id="root">ShareHouse Backend Ready</div>
</body>
</html>
"""


def _is_route_allowed_for_listener(
    listener: ListenerKind,
    path: str,
    methods: set[str],
) -> bool:
    if listener == "ingress":
        if path in _INGRESS_EXCLUDED_EXACT:
            return False
        return not any(path.startswith(pref) for pref in _INGRESS_EXCLUDED_PREFIXES)

    if listener == "portal":
        if path in _PORTAL_EXCLUDED_EXACT:
            return False
        return not any(path.startswith(pref) for pref in _PORTAL_EXCLUDED_PREFIXES)

    # listener == "core" (:8097)
    return any((m.upper(), path) in _CORE_ALLOWED_OPERATIONS for m in methods)


def _clone_filtered_router(source: APIRouter, listener: ListenerKind) -> APIRouter:
    filtered = APIRouter()
    for route in source.routes:
        if isinstance(route, APIRoute):
            route_methods = set(route.methods or {"GET"})
            if listener == "core":
                allowed_methods = {
                    m for m in route_methods if (m.upper(), route.path) in _CORE_ALLOWED_OPERATIONS
                }
                if not allowed_methods:
                    continue
                filtered.add_api_route(
                    path=route.path,
                    endpoint=route.endpoint,
                    methods=sorted(allowed_methods),
                    name=route.name,
                    response_model=route.response_model,
                    status_code=route.status_code,
                    tags=list(route.tags) if route.tags else None,
                    dependencies=list(route.dependencies) if route.dependencies else None,
                    summary=route.summary,
                    description=route.description,
                    responses=dict(route.responses) if route.responses else None,
                    include_in_schema=route.include_in_schema,
                )
            elif _is_route_allowed_for_listener(listener, route.path, route_methods):
                filtered.routes.append(route)
    return filtered


def _render_spa_index(static_dir: Path, ingress_path: str | None) -> HTMLResponse:
    index_file = static_dir / "index.html"
    raw_html = (
        index_file.read_text(encoding="utf-8") if index_file.exists() else _FALLBACK_INDEX_HTML
    )
    safe_path = escape_ingress_html_attr(ingress_path) if ingress_path else ""
    rendered = raw_html.replace("__SH_INGRESS_PATH__", safe_path)
    return HTMLResponse(
        content=rendered,
        headers={"Cache-Control": "private, no-store"},
    )


def _install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=json_error_body(exc.error_code, exc.message, exc.details),
        )

    @app.exception_handler(RbacError)
    async def _handle_rbac_error(_request: Request, exc: RbacError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=json_error_body(exc.error_code, exc.message),
        )

    @app.exception_handler(VaultLockedError)
    async def _handle_vault_locked(_request: Request, exc: VaultLockedError) -> JSONResponse:
        return JSONResponse(
            status_code=423,
            content=json_error_body("vault_locked", str(exc)),
        )

    @app.exception_handler(VaultAuthError)
    async def _handle_vault_auth(_request: Request, exc: VaultAuthError) -> JSONResponse:
        return JSONResponse(
            status_code=401,
            content=json_error_body("vault_auth_failed", str(exc)),
        )

    @app.exception_handler(VaultNotFoundError)
    async def _handle_vault_not_found(_request: Request, exc: VaultNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=404,
            content=json_error_body("vault_secret_not_found", str(exc)),
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=json_error_body(
                "validation_error",
                "Request validation failed",
                details={"errors": exc.errors()},
            ),
        )


def build_shared_runtime(
    options: RuntimeOptions | None = None,
    *,
    scrubber: LogScrubber | None = None,
    auth_cache: HaCoreAuthCache | None = None,
    rate_limiter: TokenBucketRateLimiter | None = None,
) -> tuple[ServiceRegistry, HaCoreAuthCache, TokenBucketRateLimiter]:
    """Create and initialize DB, Vault, AuditLogger, ServiceRegistry, and domain services."""
    opts = options or load_runtime_options()
    scrub = scrubber or LogScrubber()
    if opts.supervisor_token:
        scrub.register_secret(opts.supervisor_token)
    install_log_scrubber(scrub, level=opts.python_log_level())

    opts.data_dir.mkdir(parents=True, exist_ok=True)
    opts.resolved_attachments_dir.mkdir(parents=True, exist_ok=True)
    opts.resolved_backup_dir.mkdir(parents=True, exist_ok=True)

    db = DatabaseManager(opts.resolved_database_url)
    db.bootstrap_schema()

    vault = SecretVault(
        vault_db_path=opts.resolved_vault_db_path,
        master_key_path=opts.resolved_master_key_path,
        scrubber=scrub,
    )
    vault.initialize()

    audit = AuditLogger(vault)
    registry = ServiceRegistry(options=opts, db=db, vault=vault, audit=audit)
    discover_and_register_services(registry, opts)

    cache = auth_cache or HaCoreAuthCache(
        supervisor_url=opts.supervisor_url,
        supervisor_token=opts.supervisor_token,
    )
    limiter = rate_limiter or TokenBucketRateLimiter(max_attempts=5, window_seconds=900)
    return registry, cache, limiter


def create_app(
    *,
    listener: ListenerKind = "ingress",
    options: RuntimeOptions | None = None,
    registry: ServiceRegistry | None = None,
    auth_cache: HaCoreAuthCache | None = None,
    rate_limiter: TokenBucketRateLimiter | None = None,
) -> FastAPI:
    """Build a listener-scoped FastAPI ASGI application (:8099, :8098, or :8097)."""
    if registry is None:
        registry, default_cache, default_limiter = build_shared_runtime(
            options,
            auth_cache=auth_cache,
            rate_limiter=rate_limiter,
        )
        cache = auth_cache or default_cache
        limiter = rate_limiter or default_limiter
    else:
        opts = options or registry.options
        cache = auth_cache or HaCoreAuthCache(
            supervisor_url=opts.supervisor_url,
            supervisor_token=opts.supervisor_token,
        )
        limiter = rate_limiter or TokenBucketRateLimiter(max_attempts=5, window_seconds=900)

    opts = registry.options

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        startup_hooks: list[Any] = app.state.services.extra.get("startup_hooks", [])
        shutdown_hooks: list[Any] = app.state.services.extra.get("shutdown_hooks", [])
        for hook in startup_hooks:
            res = hook()
            if hasattr(res, "__await__"):
                await res
        try:
            yield
        finally:
            for hook in shutdown_hooks:
                try:
                    res = hook()
                    if hasattr(res, "__await__"):
                        await res
                except Exception:
                    logger.exception("Error during shutdown hook")
            app.state.services.db.checkpoint_truncate()
            app.state.services.vault.checkpoint_truncate()

    app = FastAPI(
        title=f"ShareHouse ({listener})",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_lifespan,
    )
    app.state.services = registry
    app.state.auth_cache = cache
    app.state.rate_limiter = limiter
    app.state.listener = listener

    _install_exception_handlers(app)

    # Dynamically discover & mount M1 + Wave 2 routers with per-listener filtering
    for mod_name in ROUTER_MODULES:
        full_name = f"sharehouse.api.routers.{mod_name}"
        try:
            mod = importlib.import_module(full_name)
        except ModuleNotFoundError as exc:
            if exc.name == full_name or (exc.name and full_name.startswith(exc.name)):
                continue
            raise
        mod_router = getattr(mod, "router", None)
        if isinstance(mod_router, APIRouter):
            filtered = _clone_filtered_router(mod_router, listener)
            if filtered.routes:
                app.include_router(filtered)

    # Static assets & SPA history fallback on :8099 and :8098 only
    if listener in {"ingress", "portal"}:
        assets_dir = opts.static_dir / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/sw.js", include_in_schema=False)
        def _service_worker() -> Response:
            sw_path = opts.static_dir / "sw.js"
            if sw_path.is_file():
                return FileResponse(
                    sw_path,
                    media_type="application/javascript",
                    headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
                )
            return Response(status_code=404)

        @app.api_route(
            "/{full_path:path}",
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
            include_in_schema=False,
        )
        def _spa_fallback(request: Request, full_path: str) -> Response:
            if full_path.startswith("api/") or full_path == "api":
                return JSONResponse(
                    status_code=404,
                    content=json_error_body("not_found", f"API endpoint '/{full_path}' not found"),
                )
            if request.method not in {"GET", "HEAD"}:
                return JSONResponse(
                    status_code=405,
                    content=json_error_body("method_not_allowed", "Method not allowed"),
                )
            # Check static file inside static_dir safely (never serve raw index.html bypassing templating)
            if full_path and full_path != "index.html":
                candidate = (opts.static_dir / full_path).resolve()
                try:
                    static_root = opts.static_dir.resolve()
                    if candidate.is_file() and candidate.is_relative_to(static_root):
                        return FileResponse(candidate)
                except OSError:
                    pass

            ingress_path: str | None = None
            if listener == "ingress":
                ingress_path = getattr(request.state, "ingress_path", None)
                if ingress_path is None and (hdr := request.headers.get("x-ingress-path")):
                    ingress_path = validate_ingress_path(hdr)
            return _render_spa_index(opts.static_dir, ingress_path)

    # Attach listener-specific ASGI security boundary middleware (outermost)
    if listener == "ingress":
        app.add_middleware(
            IngressAuthMiddleware,
            options=opts,
            db=registry.db,
            audit=registry.audit,
        )
    elif listener == "portal":
        app.add_middleware(PortalIsolationMiddleware)
    else:
        app.add_middleware(
            CoreIntegrationAuthMiddleware,
            options=opts,
            vault=registry.vault,
        )

    return app


def create_ingress_app(
    options: RuntimeOptions | None = None,
    *,
    registry: ServiceRegistry | None = None,
    auth_cache: HaCoreAuthCache | None = None,
    rate_limiter: TokenBucketRateLimiter | None = None,
) -> FastAPI:
    return create_app(
        listener="ingress",
        options=options,
        registry=registry,
        auth_cache=auth_cache,
        rate_limiter=rate_limiter,
    )


def create_portal_app(
    options: RuntimeOptions | None = None,
    *,
    registry: ServiceRegistry | None = None,
    auth_cache: HaCoreAuthCache | None = None,
    rate_limiter: TokenBucketRateLimiter | None = None,
) -> FastAPI:
    return create_app(
        listener="portal",
        options=options,
        registry=registry,
        auth_cache=auth_cache,
        rate_limiter=rate_limiter,
    )


def create_core_integration_app(
    options: RuntimeOptions | None = None,
    *,
    registry: ServiceRegistry | None = None,
    auth_cache: HaCoreAuthCache | None = None,
    rate_limiter: TokenBucketRateLimiter | None = None,
) -> FastAPI:
    return create_app(
        listener="core",
        options=options,
        registry=registry,
        auth_cache=auth_cache,
        rate_limiter=rate_limiter,
    )
