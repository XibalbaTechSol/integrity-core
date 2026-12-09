"""In-process SSE broadcast hub for `/v1/stream` and `/v1/agent/{id}/stream` (port of `stream.rs`)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

CHANNEL_CAPACITY: int = 1024


@dataclass(frozen=True)
class TelemetryStreamEvent:
    agent_id: str
    event_id: UUID
    flagged: bool
    created_at: datetime

    @property
    def sse_event_name(self) -> str:
        return "telemetry"

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "TelemetryEvent",
            "agent_id": self.agent_id,
            "event_id": str(self.event_id),
            "flagged": self.flagged,
            "created_at": self.created_at.isoformat(),
        }


@dataclass(frozen=True)
class OtelSpanStreamEvent:
    agent_id: str
    trace_id: str
    span_id: str
    name: str

    @property
    def sse_event_name(self) -> str:
        return "otel_span"

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "OtelSpan",
            "agent_id": self.agent_id,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "name": self.name,
        }


@dataclass(frozen=True)
class AisUpdateStreamEvent:
    agent_id: str
    payload: dict[str, Any]

    @property
    def sse_event_name(self) -> str:
        return "ais_update"

    def to_dict(self) -> dict[str, Any]:
        return {"type": "AisUpdate", **self.payload}


StreamEvent = TelemetryStreamEvent | OtelSpanStreamEvent | AisUpdateStreamEvent


def format_sse_frame(event: StreamEvent) -> str:
    """Format one Server-Sent Event frame matching `axum::response::sse::Event`."""
    try:
        data = json.dumps(event.to_dict(), separators=(",", ":"))
    except Exception:  # noqa: BLE001
        data = "{}"
    return f"event: {event.sse_event_name}\ndata: {data}\n\n"


class EventBroadcaster:
    """In-process fan-out channel matching `tokio::sync::broadcast` drop-oldest semantics."""

    def __init__(self, capacity: int = CHANNEL_CAPACITY) -> None:
        self._capacity = capacity
        self._subscribers: set[asyncio.Queue[StreamEvent]] = set()

    def publish(self, event: StreamEvent) -> int:
        delivered = 0
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
                delivered += 1
            except asyncio.QueueFull:
                pass
        return delivered

    async def subscribe(
        self,
        agent_id: str | None = None,
        *,
        keepalive_secs: float = 15.0,
    ) -> AsyncIterator[str]:
        queue: asyncio.Queue[StreamEvent] = asyncio.Queue(maxsize=self._capacity)
        self._subscribers.add(queue)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=keepalive_secs)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if agent_id is not None and event.agent_id != agent_id:
                    continue
                yield format_sse_frame(event)
        finally:
            self._subscribers.discard(queue)
