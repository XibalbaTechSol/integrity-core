"""Caller evidence for routes scheduled for removal.

Matches Rust backend/src/legacy_access.rs.
Emits a WARNING log line per hit for deprecated legacy endpoints (e.g. POST /v1/agent/register).
"""

from __future__ import annotations

import logging
import time
from typing import Callable
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

logger = logging.getLogger("legacy_route")

MAX_HEADER_LEN = 200


def header_str(request: Request, name: str) -> str:
    val = request.headers.get(name)
    if val is None:
        return "-"
    return val[:MAX_HEADER_LEN]


class LegacyAccessMiddleware(BaseHTTPMiddleware):
    """Middleware to log hits to legacy endpoints."""

    def __init__(self, app, legacy_paths: set[str] | None = None):
        super().__init__(app)
        self.legacy_paths = legacy_paths or {"/v1/agent/register"}

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        path = request.url.path
        if path not in self.legacy_paths:
            return await call_next(request)

        started = time.perf_counter()
        method = request.method
        user_agent = header_str(request, "user-agent")
        x_forwarded_for = header_str(request, "x-forwarded-for")
        client = x_forwarded_for.split(",")[0].strip() if x_forwarded_for != "-" else "-"

        response = await call_next(request)

        latency_ms = int((time.perf_counter() - started) * 1000)
        logger.warning(
            "legacy route hit: method=%s path=%s status=%d latency_ms=%d user_agent=%s client=%s",
            method,
            path,
            response.status_code,
            latency_ms,
            user_agent,
            client,
        )
        return response
