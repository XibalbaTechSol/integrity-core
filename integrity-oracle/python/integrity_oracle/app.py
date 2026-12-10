"""FastAPI Application factory for Integrity Oracle."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI

from integrity_oracle.routes import build_router
from integrity_oracle.state import AppState

logger = logging.getLogger(__name__)


def create_app(state: AppState) -> FastAPI:
    """Create and configure the FastAPI application using the provided AppState."""
    return build_router(state)
