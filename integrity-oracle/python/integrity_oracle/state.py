"""Shared application state matching Rust backend/src/lib.rs AppState."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
import asyncpg
from fastapi import Request

from integrity_oracle.chain import ChainClient
from integrity_oracle.config import Config
from integrity_oracle.ratelimit import RateLimiter
from integrity_oracle.stream import EventBroadcaster


@dataclass
class AppState:
    pool: asyncpg.Pool
    rate_limiter: RateLimiter | None = None
    chain: ChainClient | None = None
    config: Config | None = None
    broadcaster: EventBroadcaster | None = None
    # Identity v2 subject persistence. None means "build the Postgres-backed store from
    # `pool`"; tests inject an in-memory store here instead of mocking asyncpg.
    subject_store: Any | None = None

    @property
    def db_pool(self) -> asyncpg.Pool:
        return self.pool

    @property
    def stream_broadcaster(self) -> EventBroadcaster | None:
        return self.broadcaster


def get_state(request: Request) -> AppState:
    """FastAPI dependency to extract AppState from app.state."""
    return request.app.state.app_state
