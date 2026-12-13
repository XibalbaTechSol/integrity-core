"""Main application entrypoint running both HTTP and gRPC OTLP servers concurrently."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from typing import Any

import uvicorn

from integrity_oracle.app import create_app
from integrity_oracle.config import Config
from integrity_oracle.db import close_db_pool, create_db_pool, run_migrations
from integrity_oracle.otlp import run_otlp_grpc_server
from integrity_oracle.ratelimit import InMemoryRateLimiter
from integrity_oracle.state import AppState
from integrity_oracle.stream import StreamBroadcaster

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("integrity_oracle")


async def serve() -> None:
    config = Config.from_env()
    logger.info("Initializing Integrity Oracle (bind=%s otlp=%s)", config.bind_addr, config.otlp_grpc_addr)

    # Database pool
    from integrity_oracle.transport_security import redact_url

    logger.info("Connecting to database at %s", redact_url(config.database_url))
    db_pool = await create_db_pool(config.database_url)

    # Run DB migrations
    logger.info("Running database migrations...")
    try:
        await run_migrations(db_pool)
        logger.info("Migrations completed successfully.")
    except Exception as exc:
        logger.error("Migration failed or skipped: %s", exc)

    # Rate limiter & stream broadcaster
    rate_limiter = InMemoryRateLimiter(
        limit_per_minute=config.telemetry_rate_limit_per_minute,
    )
    stream_broadcaster = StreamBroadcaster()

    # Application state
    state = AppState(
        db_pool=db_pool,
        config=config,
        rate_limiter=rate_limiter,
        stream_broadcaster=stream_broadcaster,
    )

    # FastAPI HTTP app
    app = create_app(state)

    # Host and port parsing
    http_host, http_port_str = config.bind_addr.split(":")
    http_port = int(http_port_str)

    uvi_config = uvicorn.Config(
        app=app,
        host=http_host,
        port=http_port,
        log_level="info",
        access_log=True,
    )
    server = uvicorn.Server(uvi_config)

    # Setup OTLP gRPC task
    otlp_task = asyncio.create_task(
        run_otlp_grpc_server(
            addr=config.otlp_grpc_addr,
            db_pool=db_pool,
            config=config,
            rate_limiter=rate_limiter,
        )
    )

    logger.info("HTTP API listening on %s", config.bind_addr)
    logger.info("OTLP gRPC listening on %s", config.otlp_grpc_addr)

    # Run HTTP server
    try:
        await server.serve()
    finally:
        otlp_task.cancel()
        await close_db_pool(db_pool)
        logger.info("Integrity Oracle shutdown complete.")


def main() -> None:
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        logger.info("Terminated by user.")


if __name__ == "__main__":
    main()
