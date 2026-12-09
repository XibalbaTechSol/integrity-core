"""Real OTLP/gRPC receiver for traces, metrics, and logs (port of `otlp.rs`)."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import grpc
from opentelemetry.proto.collector.logs.v1 import (
    logs_service_pb2,
    logs_service_pb2_grpc,
)
from opentelemetry.proto.collector.metrics.v1 import (
    metrics_service_pb2,
    metrics_service_pb2_grpc,
)
from opentelemetry.proto.collector.trace.v1 import (
    trace_service_pb2,
    trace_service_pb2_grpc,
)
from opentelemetry.proto.common.v1 import common_pb2
from opentelemetry.proto.trace.v1 import trace_pb2

from integrity_oracle import identity, phi
from integrity_oracle.stream import OtelSpanStreamEvent

AGENT_ID_ATTRIBUTE_KEY: str = "integrity.agent.id"
EVIDENCE_TIER_UNSIGNED_VENDOR: str = "unsigned_vendor"

_SPAN_KIND_NAMES: dict[int, str] = {
    trace_pb2.Span.SPAN_KIND_UNSPECIFIED: "SPAN_KIND_UNSPECIFIED",
    trace_pb2.Span.SPAN_KIND_INTERNAL: "SPAN_KIND_INTERNAL",
    trace_pb2.Span.SPAN_KIND_SERVER: "SPAN_KIND_SERVER",
    trace_pb2.Span.SPAN_KIND_CLIENT: "SPAN_KIND_CLIENT",
    trace_pb2.Span.SPAN_KIND_PRODUCER: "SPAN_KIND_PRODUCER",
    trace_pb2.Span.SPAN_KIND_CONSUMER: "SPAN_KIND_CONSUMER",
}

_STATUS_CODE_NAMES: dict[int, str] = {
    trace_pb2.Status.STATUS_CODE_UNSET: "STATUS_CODE_UNSET",
    trace_pb2.Status.STATUS_CODE_OK: "STATUS_CODE_OK",
    trace_pb2.Status.STATUS_CODE_ERROR: "STATUS_CODE_ERROR",
}


def any_value_to_json(value: common_pb2.AnyValue) -> Any:
    kind = value.WhichOneof("value")
    if kind == "string_value":
        return value.string_value
    if kind == "bool_value":
        return value.bool_value
    if kind == "int_value":
        return value.int_value
    if kind == "double_value":
        return value.double_value if math.isfinite(value.double_value) else None
    if kind == "array_value":
        return [any_value_to_json(v) for v in value.array_value.values]
    if kind == "kvlist_value":
        return kv_list_to_json(value.kvlist_value.values)
    if kind == "bytes_value":
        return value.bytes_value.hex()
    return None


def kv_list_to_json(kvs: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for kv in kvs:
        if kv.HasField("value"):
            result[kv.key] = any_value_to_json(kv.value)
    return result


def extract_agent_id(resource: Any) -> str | None:
    if resource is None:
        return None
    for kv in resource.attributes:
        if (
            kv.key == AGENT_ID_ATTRIBUTE_KEY
            and kv.HasField("value")
            and kv.value.WhichOneof("value") == "string_value"
        ):
            return str(kv.value.string_value)
    return None


def hex_id_or_none(raw: bytes) -> str | None:
    if not raw or all(b == 0 for b in raw):
        return None
    return raw.hex()


def span_kind_name(kind: int) -> str:
    return _SPAN_KIND_NAMES.get(kind, "SPAN_KIND_UNSPECIFIED")


def span_status_name(status: Any) -> str:
    if status is None:
        return "STATUS_CODE_UNSET"
    return _STATUS_CODE_NAMES.get(status.code, "STATUS_CODE_UNSET")


def nanos_to_datetime(nanos: int) -> datetime:
    return datetime.fromtimestamp(nanos / 1_000_000_000, tz=UTC)


@dataclass
class MetricPoint:
    data_type: str
    temporality: str
    value: float
    attributes: dict[str, Any]
    start_time: datetime | None
    time: datetime


def _temporality_name(t: int) -> str:
    if t == 1:
        return "delta"
    if t == 2:
        return "cumulative"
    return "unspecified"


def _number_value(p: Any) -> float:
    kind = p.WhichOneof("value")
    if kind == "as_double":
        return float(p.as_double)
    if kind == "as_int":
        return float(p.as_int)
    return 0.0


def metric_points(metric: Any) -> list[MetricPoint]:
    data_kind = metric.WhichOneof("data")
    out: list[MetricPoint] = []
    if data_kind == "sum":
        temp = _temporality_name(metric.sum.aggregation_temporality)
        for p in metric.sum.data_points:
            out.append(
                MetricPoint(
                    data_type="sum",
                    temporality=temp,
                    value=_number_value(p),
                    attributes=kv_list_to_json(p.attributes),
                    start_time=nanos_to_datetime(p.start_time_unix_nano)
                    if p.start_time_unix_nano > 0
                    else None,
                    time=nanos_to_datetime(p.time_unix_nano),
                )
            )
    elif data_kind == "gauge":
        for p in metric.gauge.data_points:
            out.append(
                MetricPoint(
                    data_type="gauge",
                    temporality="unspecified",
                    value=_number_value(p),
                    attributes=kv_list_to_json(p.attributes),
                    start_time=nanos_to_datetime(p.start_time_unix_nano)
                    if p.start_time_unix_nano > 0
                    else None,
                    time=nanos_to_datetime(p.time_unix_nano),
                )
            )
    elif data_kind == "histogram":
        temp = _temporality_name(metric.histogram.aggregation_temporality)
        for p in metric.histogram.data_points:
            attrs = kv_list_to_json(p.attributes)
            attrs["histogram.count"] = p.count
            attrs["histogram.bucket_counts"] = list(p.bucket_counts)
            attrs["histogram.explicit_bounds"] = list(p.explicit_bounds)
            out.append(
                MetricPoint(
                    data_type="histogram",
                    temporality=temp,
                    value=float(p.sum) if p.HasField("sum") else 0.0,
                    attributes=attrs,
                    start_time=nanos_to_datetime(p.start_time_unix_nano)
                    if p.start_time_unix_nano > 0
                    else None,
                    time=nanos_to_datetime(p.time_unix_nano),
                )
            )
    return out


async def _check_otlp_auth(state: Any, context: grpc.aio.ServicerContext) -> None:
    expected = state.config.oracle_api_key
    if not expected:
        return
    metadata = dict(context.invocation_metadata() or ())
    auth = metadata.get("authorization", "")
    if auth not in (expected, f"Bearer {expected}"):
        await context.abort(grpc.StatusCode.UNAUTHENTICATED, "invalid or missing api key")


async def _check_otlp_rate_limit(
    state: Any, agent_id: str, context: grpc.aio.ServicerContext
) -> None:
    window = int(datetime.now(UTC).timestamp()) // 60
    count = await state.rate_limiter.hit(f"ratelimit:otlp:{agent_id}", window)
    limit = state.config.telemetry_rate_limit_per_minute
    if count > limit:
        await context.abort(
            grpc.StatusCode.RESOURCE_EXHAUSTED,
            f"otlp span export rate limit exceeded ({limit} spans/min) for agent {agent_id}",
        )


async def _apply_backstop_or_abort(
    state: Any, hits: list[str], context: grpc.aio.ServicerContext
) -> list[str] | None:
    try:
        return phi.apply_backstop(state.config.phi_backstop_mode, hits)
    except phi.PhiBackstopRejected as exc:
        await context.abort(
            grpc.StatusCode.INVALID_ARGUMENT,
            f"payload rejected: possible unredacted PHI/PII/secret detected "
            f"(categories: {exc.categories!r})",
        )
        return None


class OtlpTraceService(trace_service_pb2_grpc.TraceServiceServicer):
    def __init__(self, state: Any, db_module: Any) -> None:
        self._state = state
        self._db = db_module

    async def Export(
        self,
        request: trace_service_pb2.ExportTraceServiceRequest,
        context: grpc.aio.ServicerContext,
    ) -> trace_service_pb2.ExportTraceServiceResponse:
        await _check_otlp_auth(self._state, context)
        for rs in request.resource_spans:
            agent_id = extract_agent_id(rs.resource if rs.HasField("resource") else None)
            if not agent_id:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    f"resource missing required '{AGENT_ID_ATTRIBUTE_KEY}' attribute",
                )
                return trace_service_pb2.ExportTraceServiceResponse()
            await _check_otlp_rate_limit(self._state, agent_id, context)

            for ss in rs.scope_spans:
                for span in ss.spans:
                    attributes = kv_list_to_json(span.attributes)
                    identity.sanitize_attributes(attributes)
                    hits: list[str] = []
                    phi.scan_json_value({"name": span.name, "attributes": attributes}, hits)
                    phi_flags = await _apply_backstop_or_abort(self._state, hits, context)

                    trace_id = span.trace_id.hex()
                    span_id = span.span_id.hex()
                    parent_span_id = hex_id_or_none(span.parent_span_id)
                    await self._db.insert_otel_span(
                        self._state.pool,
                        uuid4(),
                        agent_id,
                        trace_id,
                        span_id,
                        parent_span_id,
                        span.name,
                        span_kind_name(span.kind),
                        nanos_to_datetime(span.start_time_unix_nano),
                        nanos_to_datetime(span.end_time_unix_nano),
                        span_status_name(span.status if span.HasField("status") else None),
                        attributes,
                        phi_flags,
                    )
                    self._state.broadcaster.publish(
                        OtelSpanStreamEvent(
                            agent_id=agent_id,
                            trace_id=trace_id,
                            span_id=span_id,
                            name=span.name,
                        )
                    )
        return trace_service_pb2.ExportTraceServiceResponse()


class OtlpMetricsService(metrics_service_pb2_grpc.MetricsServiceServicer):
    def __init__(self, state: Any, db_module: Any) -> None:
        self._state = state
        self._db = db_module

    async def Export(
        self,
        request: metrics_service_pb2.ExportMetricsServiceRequest,
        context: grpc.aio.ServicerContext,
    ) -> metrics_service_pb2.ExportMetricsServiceResponse:
        await _check_otlp_auth(self._state, context)
        for rm in request.resource_metrics:
            agent_id = extract_agent_id(rm.resource if rm.HasField("resource") else None)
            if not agent_id:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    f"resource missing required '{AGENT_ID_ATTRIBUTE_KEY}' attribute",
                )
                return metrics_service_pb2.ExportMetricsServiceResponse()
            await _check_otlp_rate_limit(self._state, agent_id, context)

            for sm in rm.scope_metrics:
                for metric in sm.metrics:
                    description = metric.description or None
                    unit = metric.unit or None
                    for point in metric_points(metric):
                        identity.sanitize_attributes(point.attributes)
                        hits: list[str] = []
                        phi.scan_json_value(
                            {"name": metric.name, "attributes": point.attributes}, hits
                        )
                        phi_flags = await _apply_backstop_or_abort(self._state, hits, context)
                        await self._db.insert_otel_metric(
                            self._state.pool,
                            uuid4(),
                            agent_id,
                            metric.name,
                            description,
                            unit,
                            point.data_type,
                            point.temporality,
                            point.value,
                            point.attributes,
                            point.start_time,
                            point.time,
                            EVIDENCE_TIER_UNSIGNED_VENDOR,
                            phi_flags,
                        )
        return metrics_service_pb2.ExportMetricsServiceResponse()


class OtlpLogsService(logs_service_pb2_grpc.LogsServiceServicer):
    def __init__(self, state: Any, db_module: Any) -> None:
        self._state = state
        self._db = db_module

    async def Export(
        self,
        request: logs_service_pb2.ExportLogsServiceRequest,
        context: grpc.aio.ServicerContext,
    ) -> logs_service_pb2.ExportLogsServiceResponse:
        await _check_otlp_auth(self._state, context)
        for rl in request.resource_logs:
            agent_id = extract_agent_id(rl.resource if rl.HasField("resource") else None)
            if not agent_id:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    f"resource missing required '{AGENT_ID_ATTRIBUTE_KEY}' attribute",
                )
                return logs_service_pb2.ExportLogsServiceResponse()
            await _check_otlp_rate_limit(self._state, agent_id, context)

            for sl in rl.scope_logs:
                for record in sl.log_records:
                    attributes = kv_list_to_json(record.attributes)
                    identity.sanitize_attributes(attributes)
                    body: str | None = None
                    if record.HasField("body"):
                        body_val = any_value_to_json(record.body)
                        if isinstance(body_val, str):
                            body = body_val
                        elif body_val is not None:
                            body = json.dumps(body_val)

                    hits: list[str] = []
                    phi.scan_json_value({"body": body, "attributes": attributes}, hits)
                    phi_flags = await _apply_backstop_or_abort(self._state, hits, context)

                    event_name = record.event_name or (
                        attributes.get("event.name")
                        if isinstance(attributes.get("event.name"), str)
                        else None
                    )
                    ts_nanos = (
                        record.time_unix_nano
                        if record.time_unix_nano > 0
                        else record.observed_time_unix_nano
                    )
                    await self._db.insert_otel_log(
                        self._state.pool,
                        uuid4(),
                        agent_id,
                        event_name,
                        record.severity_text or None,
                        record.severity_number if record.severity_number != 0 else None,
                        body,
                        attributes,
                        hex_id_or_none(record.trace_id),
                        hex_id_or_none(record.span_id),
                        nanos_to_datetime(ts_nanos),
                        EVIDENCE_TIER_UNSIGNED_VENDOR,
                        phi_flags,
                    )
        return logs_service_pb2.ExportLogsServiceResponse()


def build_otlp_grpc_server(state: Any, db_module: Any, bind_addr: str) -> grpc.aio.Server:
    """Create a `grpc.aio.Server` serving OTLP Trace, Metrics, and Logs on `bind_addr`."""
    server = grpc.aio.server()
    trace_service_pb2_grpc.add_TraceServiceServicer_to_server(
        OtlpTraceService(state, db_module), server
    )
    metrics_service_pb2_grpc.add_MetricsServiceServicer_to_server(
        OtlpMetricsService(state, db_module), server
    )
    logs_service_pb2_grpc.add_LogsServiceServicer_to_server(
        OtlpLogsService(state, db_module), server
    )
    server.add_insecure_port(bind_addr)
    return server
