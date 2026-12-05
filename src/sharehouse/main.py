"""ShareHouse single-process entrypoint running :8099 (and opt-in :8098 / :8097)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys

import uvicorn

from sharehouse.api.app import (
    build_shared_runtime,
    create_core_integration_app,
    create_ingress_app,
    create_portal_app,
)
from sharehouse.config import load_runtime_options

logger = logging.getLogger(__name__)


async def serve_all() -> None:
    options = load_runtime_options()
    logging.basicConfig(
        level=options.python_log_level(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stdout,
    )

    registry, auth_cache, rate_limiter = build_shared_runtime(options)
    ingress_app = create_ingress_app(
        options=options,
        registry=registry,
        auth_cache=auth_cache,
        rate_limiter=rate_limiter,
    )

    servers: list[uvicorn.Server] = [
        uvicorn.Server(
            uvicorn.Config(
                ingress_app,
                host="0.0.0.0",
                port=options.ingress_port,
                log_level=logging.getLevelName(options.python_log_level()).lower(),
                workers=1,
            )
        )
    ]

    if options.external_portal_enabled:
        portal_app = create_portal_app(
            options=options,
            registry=registry,
            auth_cache=auth_cache,
            rate_limiter=rate_limiter,
        )
        servers.append(
            uvicorn.Server(
                uvicorn.Config(
                    portal_app,
                    host="0.0.0.0",
                    port=options.portal_port,
                    log_level=logging.getLevelName(options.python_log_level()).lower(),
                    workers=1,
                )
            )
        )

    if options.core_integration_enabled:
        core_app = create_core_integration_app(
            options=options,
            registry=registry,
            auth_cache=auth_cache,
            rate_limiter=rate_limiter,
        )
        servers.append(
            uvicorn.Server(
                uvicorn.Config(
                    core_app,
                    host="0.0.0.0",
                    port=options.core_integration_port,
                    log_level=logging.getLevelName(options.python_log_level()).lower(),
                    workers=1,
                )
            )
        )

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
