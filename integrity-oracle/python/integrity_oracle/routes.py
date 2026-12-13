"""Router assembly and middleware configuration for Integrity Oracle."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from integrity_oracle.error import AppError, app_error_handler
from integrity_oracle.handlers.agents import router as agents_router
from integrity_oracle.handlers.subjects import router as subjects_router
from integrity_oracle.handlers.ais import router as ais_router
from integrity_oracle.handlers.audit import router as audit_router
from integrity_oracle.handlers.shield import router as shield_router
from integrity_oracle.handlers.stream import router as stream_router
from integrity_oracle.handlers.telemetry import router as telemetry_router
from integrity_oracle.handlers.verification import router as verification_router
from integrity_oracle.handlers.xns import router as xns_router
from integrity_oracle.legacy_access import LegacyAccessMiddleware
from integrity_oracle.state import AppState

logger = logging.getLogger(__name__)


def build_router(state: AppState) -> FastAPI:
    """Construct the FastAPI application with all routes, middleware, and state."""
    app = FastAPI(
        title="integrity-oracle",
        version="0.1.0",
        description="Integrity Oracle HTTP and REST API service.",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    # Attach state to app
    app.state.app_state = state

    # Register central AppError exception handler
    app.add_exception_handler(AppError, app_error_handler)

    # Error-body parity with the canonical Rust oracle: every error is
    # {"error": "<message>"}. Handlers raising HTTPException(detail={"error": ...})
    # would otherwise surface as {"detail": {"error": ...}}.
    from starlette.exceptions import HTTPException as StarletteHTTPException

    async def http_exception_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict) and "error" in detail:
            return JSONResponse(status_code=exc.status_code, content={"error": detail["error"]})
        return JSONResponse(status_code=exc.status_code, content={"error": str(detail)})

    app.add_exception_handler(StarletteHTTPException, http_exception_handler)

    # CORS middleware. Origins come from CORS_ALLOWED_ORIGINS (config.py):
    # "*" only outside production, and credentials are never combined with a
    # wildcard origin (that pairing lets any site ride a victim's browser).
    cors_origins = list(getattr(state.config, "cors_allowed_origins", ["*"]))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=bool(cors_origins) and "*" not in cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization"],
    )

    # Legacy access tracking middleware
    app.add_middleware(LegacyAccessMiddleware)

    # Top-level health and root endpoints
    @app.get("/healthz", tags=["health"])
    @app.get("/health", tags=["health"])
    async def health_check() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", tags=["root"])
    async def root_index() -> dict[str, str]:
        return {
            "service": "integrity-oracle",
            "version": "0.1.0",
            "status": "running",
        }

    # Mount sub-routers
    app.include_router(agents_router)
    app.include_router(subjects_router)
    app.include_router(xns_router)
    app.include_router(verification_router)
    app.include_router(telemetry_router)
    app.include_router(ais_router)
    app.include_router(audit_router)
    app.include_router(shield_router)
    app.include_router(stream_router)

    return app
