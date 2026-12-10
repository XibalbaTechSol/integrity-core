from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
import pytest
from opentelemetry.proto.common.v1 import common_pb2
from opentelemetry.proto.resource.v1 import resource_pb2
from opentelemetry.proto.trace.v1 import trace_pb2
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2

from integrity_oracle.otlp import (
    AGENT_ID_ATTRIBUTE_KEY,
    extract_agent_id,
    hex_id_or_none,
    nanos_to_datetime,
    any_value_to_json,
    kv_list_to_json,
    span_kind_name,
    span_status_name,
    OtlpTraceService,
)
from integrity_oracle.config import Config, PhiBackstopMode
from integrity_oracle.ratelimit import RateLimiter
from integrity_oracle.stream import EventBroadcaster


def test_hex_id_or_none():
    assert hex_id_or_none(b"") is None
    assert hex_id_or_none(bytes(8)) is None
    assert hex_id_or_none(b"\x01\x02\x03\x04") == "01020304"


def test_nanos_to_datetime():
    dt = nanos_to_datetime(1_700_000_000_000_000_000)
    assert dt.year == 2023


def test_kv_and_any_value_conversion():
    kv = common_pb2.KeyValue(
        key="test_key",
        value=common_pb2.AnyValue(string_value="test_val")
    )
    res = kv_list_to_json([kv])
    assert res == {"test_key": "test_val"}


def test_extract_agent_id():
    res = resource_pb2.Resource()
    assert extract_agent_id(res) is None

    res.attributes.append(
        common_pb2.KeyValue(
            key=AGENT_ID_ATTRIBUTE_KEY,
            value=common_pb2.AnyValue(string_value="did:integrity:agent-007"),
        )
    )
    assert extract_agent_id(res) == "did:integrity:agent-007"


def test_span_kind_and_status():
    assert span_kind_name(1) == "SPAN_KIND_INTERNAL"
    st = trace_pb2.Status(code=trace_pb2.Status.STATUS_CODE_OK)
    assert span_status_name(st) == "STATUS_CODE_OK"


@pytest.mark.asyncio
async def test_otlp_trace_service_export():
    state = MagicMock()
    state.config = MagicMock()
    state.config.oracle_api_key = None
    state.config.phi_backstop_mode = PhiBackstopMode.OFF
    state.config.telemetry_rate_limit_per_minute = 1000
    state.rate_limiter = RateLimiter.local_only()
    state.pool = None
    state.broadcaster = EventBroadcaster()

    service = OtlpTraceService(state)
    context = AsyncMock()

    req = trace_service_pb2.ExportTraceServiceRequest()
    resource_spans = req.resource_spans.add()
    resource_spans.resource.attributes.append(
        common_pb2.KeyValue(
            key=AGENT_ID_ATTRIBUTE_KEY,
            value=common_pb2.AnyValue(string_value="did:integrity:test_agent"),
        )
    )
    scope_spans = resource_spans.scope_spans.add()
    span = scope_spans.spans.add()
    span.name = "test_run"
    span.trace_id = bytes(range(16))
    span.span_id = bytes(range(8))
    span.start_time_unix_nano = 1_700_000_000_000_000_000
    span.end_time_unix_nano = 1_700_000_001_000_000_000

    resp = await service.Export(req, context)
    assert resp is not None
