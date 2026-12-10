"""Live Server-Sent Events (SSE) streaming.

Matches Rust backend/src/stream.rs.
Pushes AIS updates and raw ingestion events to connected clients.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from typing import AsyncGenerator, Dict, Literal, Optional, Set, Union
from uuid import UUID

from pydantic import BaseModel, Field

CHANNEL_CAPACITY = 1024


class TelemetryStreamEvent(BaseModel):
    type: Literal["TelemetryEvent"] = "TelemetryEvent"
    agent_id: str
    event_id: UUID
    flagged: bool
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class OtelSpanStreamEvent(BaseModel):
    type: Literal["OtelSpan"] = "OtelSpan"
    agent_id: str
    trace_id: str
    span_id: str
    name: str


class AisUpdateStreamEvent(BaseModel):
    type: Literal["AisUpdate"] = "AisUpdate"
    agent_id: str
    ais_score: float
    ground_truth_score: float
    integrity_tier: int
    reputation_score: float
    confidence_interval: float
    observation_count: int
    last_observation_timestamp: Optional[datetime] = None


StreamEvent = Union[TelemetryStreamEvent, OtelSpanStreamEvent, AisUpdateStreamEvent]


def event_agent_id(event: StreamEvent) -> str:
    return event.agent_id


def event_sse_name(event: StreamEvent) -> str:
    if isinstance(event, TelemetryStreamEvent):
        return "telemetry"
    elif isinstance(event, OtelSpanStreamEvent):
        return "otel_span"
    elif isinstance(event, AisUpdateStreamEvent):
        return "ais_update"
    return "message"


def to_sse_payload(event: StreamEvent) -> str:
    """Format as Server-Sent Event text: event: ...\ndata: ...\n\n"""
    name = event_sse_name(event)
    data = event.model_dump_json()
    return f"event: {name}\ndata: {data}\n\n"


class EventBroadcaster:
    """In-process pub/sub broadcaster matching tokio::sync::broadcast."""

    def __init__(self, capacity: int = CHANNEL_CAPACITY) -> None:
        self.capacity = capacity
        self._subscribers: Set[asyncio.Queue[StreamEvent]] = set()
        self._lock = asyncio.Lock()

    async def subscribe(self) -> asyncio.Queue[StreamEvent]:
        queue: asyncio.Queue[StreamEvent] = asyncio.Queue(maxsize=self.capacity)
        async with self._lock:
            self._subscribers.add(queue)
        return queue

    async def unsubscribe(self, queue: asyncio.Queue[StreamEvent]) -> None:
        async with self._lock:
            self._subscribers.discard(queue)

    async def publish(self, event: StreamEvent) -> int:
        """Publish event to all subscribers. Drops oldest item if queue is full."""
        async with self._lock:
            subscribers = list(self._subscribers)

        count = 0
        for queue in subscribers:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
                count += 1
            except asyncio.QueueFull:
                pass
        return count


StreamBroadcaster = EventBroadcaster
