"""ShareHouse single-process entrypoint running :8099 (and opt-in :8098 / :8097)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys

import uvicorn
from fastapi import FastAPI

from sharehouse.api.app import (
    build_shared_runtime,
    create_core_integration_app,
    create_ingress_app,
    create_portal_app,
)
from sharehouse.config import RuntimeOptions, load_runtime_options
from sharehouse.contracts import ServiceRegistry
from sharehouse.security.auth_ingress import HaCoreAuthCache
from sharehouse.security.auth_portal import TokenBucketRateLimiter

logger = logging.getLogger(__name__)


def build_listener_specs(
    options: RuntimeOptions,
    *,
    registry: ServiceRegistry,
    auth_cache: HaCoreAuthCache,
    rate_limiter: TokenBucketRateLimiter,
) -> list[tuple[str, int, FastAPI]]:
    """Build (listener_name, port, app) specifications for HAOS or standalone mode.

    When `standalone_mode` is False (default HAOS Supervisor mode), Listener A (:8099
    HA Ingress) is always bound with its fail-closed `172.30.32.2` IP allowlist and
    :8098/:8097 remain strictly opt-in.

    When `standalone_mode` is True (Docker Compose standalone profile), Listener A
    (:8099 HA Ingress) is skipped so ShareHouse boots with zero Supervisor dependency
    and serves Listener B (:8098 External Portal) by default.
    """
    specs: list[tuple[str, int, FastAPI]] = []

    if not options.standalone_mode:
        ingress_app = create_ingress_app(
            options=options,
            registry=registry,
            auth_cache=auth_cache,
            rate_limiter=rate_limiter,
        )
        specs.append(("ingress", options.ingress_port, ingress_app))

    if options.external_portal_enabled:
        portal_app = create_portal_app(
            options=options,
            registry=registry,
            auth_cache=auth_cache,
            rate_limiter=rate_limiter,
        )
        specs.append(("portal", options.portal_port, portal_app))

    if options.core_integration_enabled:
        core_app = create_core_integration_app(
            options=options,
            registry=registry,
            auth_cache=auth_cache,
            rate_limiter=rate_limiter,
        )
        specs.append(("core", options.core_integration_port, core_app))

    if not specs:
        raise RuntimeError(
            "No HTTP listeners enabled: standalone_mode requires external_portal_enabled=True"
        )

    return specs


async def serve_all(
    options: RuntimeOptions | None = None,
    *,
    host: str = "0.0.0.0",
) -> None:
    opts = options or load_runtime_options()
    logging.basicConfig(
        level=opts.python_log_level(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )

    if opts.standalone_mode:
        for directory in (opts.bank_imports_dir, opts.vendor_templates_dir):
            with contextlib.suppress(OSError):
                directory.mkdir(parents=True, exist_ok=True)

    registry, auth_cache, rate_limiter = build_shared_runtime(opts)
    if opts.ha_long_lived_token:
        registry.vault.scrubber.register_secret(opts.ha_long_lived_token)

    listener_specs = build_listener_specs(
        opts,
        registry=registry,
        auth_cache=auth_cache,
        rate_limiter=rate_limiter,
    )

    if opts.standalone_mode:
        ha_bridge = (
            "HA Core LLAT"
            if (not opts.supervisor_token and opts.ha_url and opts.ha_long_lived_token)
            else "disabled"
        )
        active = ", ".join(f"{name}=:{port}" for name, port, _ in listener_specs)
        logger.info(
            "Starting ShareHouse in standalone mode (%s; HA Ingress skipped; HA bridge=%s)",
            active,
            ha_bridge,
        )

    log_level_name = logging.getLevelName(opts.python_log_level()).lower()
    servers: list[uvicorn.Server] = [
        uvicorn.Server(
            uvicorn.Config(
                app,
                host=host,
                port=port,
                log_level=log_level_name,
                workers=1,
            )
        )
        for _name, port, app in listener_specs
    ]

    loop = asyncio.get_running_loop()

    def _request_shutdown() -> None:
        logger.info("Received shutdown signal; draining listeners and checkpointing SQLite WAL")
        for srv in servers:
            srv.should_exit = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_shutdown)

    try:
        await asyncio.gather(*(srv.serve() for srv in servers))
    finally:
        registry.db.close()
        registry.vault.checkpoint_truncate()


def main() -> None:
    asyncio.run(serve_all())


if __name__ == "__main__":
    main()
