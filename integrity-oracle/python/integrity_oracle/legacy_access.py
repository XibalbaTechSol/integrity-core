"""Caller evidence middleware for legacy routes scheduled for removal (port of `legacy_access.rs`)."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable

from fastapi import Request, Response

TARGET: str = "legacy_route"
MAX_HEADER_LEN: int = 200

legacy_logger = logging.getLogger(TARGET)


def _header_str(req: Request, name: str) -> str:
    val = req.headers.get(name)
    if val is None:
        return "-"
    return val[:MAX_HEADER_LEN]


async def log_legacy_hit(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    started = time.monotonic()
    method = request.method
    path = request.url.path
    user_agent = _header_str(request, "user-agent")
    xff = _header_str(request, "x-forwarded-for")
    client = xff.split(",", 1)[0].strip() or "-"

    response = await call_next(request)
    latency_ms = int((time.monotonic() - started) * 1000)

    legacy_logger.warning(
        "legacy route hit method=%s path=%s status=%d latency_ms=%d user_agent=%s client=%s",
        method,
        path,
        response.status_code,
        latency_ms,
        user_agent,
        client,
    )
    return response
