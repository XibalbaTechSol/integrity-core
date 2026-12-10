import asyncio
import logging
import pytest
from uuid import uuid4
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

from integrity_oracle.ratelimit import RateLimiter, connect_redis, LOCAL_SWEEP_THRESHOLD
from integrity_oracle.stream import (
    EventBroadcaster,
    TelemetryStreamEvent,
    OtelSpanStreamEvent,
    AisUpdateStreamEvent,
    event_agent_id,
    to_sse_payload,
)
from integrity_oracle.legacy_access import LegacyAccessMiddleware


@pytest.mark.asyncio
async def test_local_rate_limiter_counts():
    limiter = RateLimiter.local_only()
    assert await limiter.hit("ratelimit:telemetry:a", 7) == 1
    assert await limiter.hit("ratelimit:telemetry:a", 7) == 2
    assert await limiter.hit("ratelimit:telemetry:a", 7) == 3

    # Different key
    assert await limiter.hit("ratelimit:telemetry:b", 7) == 1

    # New window starts from 1
    assert await limiter.hit("ratelimit:telemetry:a", 8) == 1


@pytest.mark.asyncio
async def test_rate_limiter_sweep():
    limiter = RateLimiter.local_only()
    for i in range(LOCAL_SWEEP_THRESHOLD + 1):
        await limiter.hit(f"old:{i}", 1)
    await limiter.hit("fresh", 2)
    assert len(limiter._local) == 1


@pytest.mark.asyncio
async def test_connect_redis_invalid():
    res = await connect_redis("invalid_url", timeout=0.1)
    assert res is None


@pytest.mark.asyncio
async def test_stream_broadcaster():
    broadcaster = EventBroadcaster(capacity=10)
    queue1 = await broadcaster.subscribe()
    queue2 = await broadcaster.subscribe()

    event = OtelSpanStreamEvent(
        agent_id="did:integrity:test",
        trace_id="trace1",
        span_id="span1",
        name="test_span",
    )
    assert event_agent_id(event) == "did:integrity:test"

    published = await broadcaster.publish(event)
    assert published == 2

    e1 = await queue1.get()
    assert e1.trace_id == "trace1"

    sse_text = to_sse_payload(event)
    assert "event: otel_span" in sse_text
    assert '"trace_id":"trace1"' in sse_text

    await broadcaster.unsubscribe(queue1)
    await broadcaster.unsubscribe(queue2)


def test_legacy_access_middleware(caplog):
    async def legacy_endpoint(request):
        return JSONResponse({"status": "deprecated"})

    async def normal_endpoint(request):
        return JSONResponse({"status": "ok"})

    app = Starlette(
        routes=[
            Route("/v1/agent/register", endpoint=legacy_endpoint, methods=["POST"]),
            Route("/v1/agent/register-offchain", endpoint=normal_endpoint, methods=["POST"]),
        ]
    )
    app.add_middleware(LegacyAccessMiddleware)

    client = TestClient(app)

    with caplog.at_level(logging.WARNING, logger="legacy_route"):
        res = client.post("/v1/agent/register", json={"did": "did:integrity:123"}, headers={"User-Agent": "test-agent/1.0", "X-Forwarded-For": "192.0.2.1, 10.0.0.1"})
        assert res.status_code == 200

    assert any("legacy route hit" in record.message for record in caplog.records)
    log_text = caplog.text
    assert "method=POST" in log_text
    assert "path=/v1/agent/register" in log_text
    assert "client=192.0.2.1" in log_text
    assert "user_agent=test-agent/1.0" in log_text
