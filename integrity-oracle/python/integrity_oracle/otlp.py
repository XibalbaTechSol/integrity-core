"""OTLP/gRPC receiver matching backend/src/otlp.rs.

Receives TraceService, MetricsService, and LogsService exports over gRPC (port 4317).
Applies identity attribute stripping, PHI backstops, rate limiting, and persists
to otel_spans, otel_metrics, and otel_logs.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Sequence
from uuid import uuid4

import grpc
from opentelemetry.proto.collector.trace.v1 import (
    trace_service_pb2,
    trace_service_pb2_grpc,
)
from opentelemetry.proto.collector.metrics.v1 import (
    metrics_service_pb2,
    metrics_service_pb2_grpc,
)
from opentelemetry.proto.collector.logs.v1 import (
    logs_service_pb2,
    logs_service_pb2_grpc,
)
from opentelemetry.proto.trace.v1 import trace_pb2
from opentelemetry.proto.common.v1 import common_pb2

from integrity_oracle import db, identity, phi
from integrity_oracle.stream import OtelSpanStreamEvent

logger = logging.getLogger(__name__)

AGENT_ID_ATTRIBUTE_KEY = "integrity.agent.id"
EVIDENCE_TIER_UNSIGNED_VENDOR = "unsigned_vendor"


def hex_id_or_none(b: bytes) -> str | None:
    if not b or all(x == 0 for x in b):
        return None
    return b.hex()


def nanos_to_datetime(nanos: int) -> datetime:
    if nanos <= 0:
        return datetime.now(timezone.utc)
    return datetime.fromtimestamp(nanos / 1e9, tz=timezone.utc)


def any_value_to_json(val: common_pb2.AnyValue) -> Any:
    which = val.WhichOneof("value")
    if which == "string_value":
        return val.string_value
    elif which == "bool_value":
        return val.bool_value
    elif which == "int_value":
        return val.int_value
    elif which == "double_value":
        return val.double_value
    elif which == "array_value":
        return [any_value_to_json(v) for v in val.array_value.values]
    elif which == "kvlist_value":
        return kv_list_to_json(val.kvlist_value.values)
    elif which == "bytes_value":
        return val.bytes_value.hex()
    return None


def kv_list_to_json(kvs: Sequence[common_pb2.KeyValue]) -> dict[str, Any]:
    res: dict[str, Any] = {}
    for kv in kvs:
        res[kv.key] = any_value_to_json(kv.value)
    return res


def extract_agent_id(resource: Any) -> str | None:
    if not resource:
        return None
    for kv in resource.attributes:
        if kv.key == AGENT_ID_ATTRIBUTE_KEY:
            if kv.value.WhichOneof("value") == "string_value":
                return kv.value.string_value
    return None


def span_kind_name(kind: int) -> str:
    try:
        return trace_pb2.Span.SpanKind.Name(kind)
    except Exception:
        return "SPAN_KIND_UNSPECIFIED"


def span_status_name(status: Any) -> str:
    if not status:
        return "STATUS_CODE_UNSET"
    try:
        return trace_pb2.Status.StatusCode.Name(status.code)
    except Exception:
        return "STATUS_CODE_UNSET"


class MetricPoint:
    def __init__(
        self,
        data_type: str,
        temporality: str,
        value: float,
        attributes: dict[str, Any],
        start_time: datetime | None,
        time: datetime,
    ) -> None:
        self.data_type = data_type
        self.temporality = temporality
        self.value = value
        self.attributes = attributes
        self.start_time = start_time
        self.time = time


def metric_points(metric: Any) -> list[MetricPoint]:
    data_type = metric.WhichOneof("data")
    points: list[MetricPoint] = []

    def temporality_name(t: int) -> str:
        if t == 1:
            return "delta"
        elif t == 2:
            return "cumulative"
        return "unspecified"

    def num_val(p: Any) -> float:
        val_type = p.WhichOneof("value")
        if val_type == "as_double":
            return float(p.as_double)
        elif val_type == "as_int":
            return float(p.as_int)
        return 0.0

    def start(nanos: int) -> datetime | None:
        return nanos_to_datetime(nanos) if nanos > 0 else None

    if data_type == "sum":
        sum_data = metric.sum
        temp = temporality_name(sum_data.aggregation_temporality)
        for p in sum_data.data_points:
            points.append(
                MetricPoint(
                    data_type="sum",
                    temporality=temp,
                    value=num_val(p),
                    attributes=kv_list_to_json(p.attributes),
                    start_time=start(p.start_time_unix_nano),
                    time=nanos_to_datetime(p.time_unix_nano),
                )
            )
    elif data_type == "gauge":
        gauge_data = metric.gauge
        for p in gauge_data.data_points:
            points.append(
                MetricPoint(
                    data_type="gauge",
                    temporality="unspecified",
                    value=num_val(p),
                    attributes=kv_list_to_json(p.attributes),
                    start_time=start(p.start_time_unix_nano),
                    time=nanos_to_datetime(p.time_unix_nano),
                )
            )
    elif data_type == "histogram":
        hist_data = metric.histogram
        temp = temporality_name(hist_data.aggregation_temporality)
        for p in hist_data.data_points:
            attrs = kv_list_to_json(p.attributes)
            attrs["histogram.count"] = p.count
            attrs["histogram.bucket_counts"] = list(p.bucket_counts)
            attrs["histogram.explicit_bounds"] = list(p.explicit_bounds)
            points.append(
                MetricPoint(
                    data_type="histogram",
                    temporality=temp,
                    value=float(p.sum) if p.HasField("sum") else 0.0,
                    attributes=attrs,
                    start_time=start(p.start_time_unix_nano),
                    time=nanos_to_datetime(p.time_unix_nano),
                )
            )

    return points


async def check_otlp_auth(state: Any, context: grpc.aio.ServicerContext) -> None:
    expected_key = state.config.oracle_api_key
    if expected_key:
        metadata = dict(context.invocation_metadata())
        auth_header = metadata.get("authorization", "")
        import hmac as _hmac

        if not (_hmac.compare_digest(auth_header, expected_key) or _hmac.compare_digest(auth_header, f"Bearer {expected_key}")):
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "invalid or missing api key")


async def check_otlp_rate_limit(
    state: Any, agent_id: str, context: grpc.aio.ServicerContext
) -> None:
    window = int(datetime.now(timezone.utc).timestamp()) // 60
    limit = state.config.telemetry_rate_limit_per_minute
    count = await state.rate_limiter.hit(f"ratelimit:otlp:{agent_id}", window)
    if count > limit:
        await context.abort(
            grpc.StatusCode.RESOURCE_EXHAUSTED,
            f"otlp span export rate limit exceeded ({limit} spans/min) for agent {agent_id}",
        )


def apply_backstop_or_abort(
    state: Any, hits: list[str], context: grpc.aio.ServicerContext
) -> list[str] | None:
    try:
        return phi.apply_backstop(state.config.phi_backstop_mode, hits)
    except phi.PhiBackstopRejected as e:
        context.abort(
            grpc.StatusCode.INVALID_ARGUMENT,
            f"payload rejected: possible unredacted PHI/PII/secret detected (categories: {e.categories})",
        )


class OtlpTraceService(trace_service_pb2_grpc.TraceServiceServicer):
    def __init__(self, state: Any) -> None:
        self.state = state

    async def Export(
        self,
        request: trace_service_pb2.ExportTraceServiceRequest,
        context: grpc.aio.ServicerContext,
    ) -> trace_service_pb2.ExportTraceServiceResponse:
        await check_otlp_auth(self.state, context)

        for resource_spans in request.resource_spans:
            agent_id = extract_agent_id(resource_spans.resource)
            if not agent_id:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    f"resource missing required '{AGENT_ID_ATTRIBUTE_KEY}' attribute",
                )

            await check_otlp_rate_limit(self.state, agent_id, context)

            for scope_spans in resource_spans.scope_spans:
                for span in scope_spans.spans:
                    attributes = kv_list_to_json(span.attributes)
                    identity.sanitize_attributes(attributes)

                    hits: list[str] = []
                    phi.scan_json_value({"name": span.name, "attributes": attributes}, hits)
                    phi_flags = apply_backstop_or_abort(self.state, hits, context)

                    trace_id = span.trace_id.hex()
                    span_id = span.span_id.hex()
                    parent_span_id = hex_id_or_none(span.parent_span_id)
                    span_row_id = uuid4()

                    if self.state.pool:
                        await db.insert_otel_span(
                            self.state.pool,
                            span_row_id,
                            agent_id,
                            trace_id,
                            span_id,
                            parent_span_id,
                            span.name,
                            span_kind_name(span.kind),
                            nanos_to_datetime(span.start_time_unix_nano),
                            nanos_to_datetime(span.end_time_unix_nano),
                            span_status_name(span.status),
                            attributes,
                            phi_flags,
                        )

                    if self.state.broadcaster:
                        await self.state.broadcaster.publish(
                            OtelSpanStreamEvent(
                                agent_id=agent_id,
                                trace_id=trace_id,
                                span_id=span_id,
                                name=span.name,
                            )
                        )

        return trace_service_pb2.ExportTraceServiceResponse()


class OtlpMetricsService(metrics_service_pb2_grpc.MetricsServiceServicer):
    def __init__(self, state: Any) -> None:
        self.state = state

    async def Export(
        self,
        request: metrics_service_pb2.ExportMetricsServiceRequest,
        context: grpc.aio.ServicerContext,
    ) -> metrics_service_pb2.ExportMetricsServiceResponse:
        await check_otlp_auth(self.state, context)

        for resource_metrics in request.resource_metrics:
            agent_id = extract_agent_id(resource_metrics.resource)
            if not agent_id:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    f"resource missing required '{AGENT_ID_ATTRIBUTE_KEY}' attribute",
                )

            await check_otlp_rate_limit(self.state, agent_id, context)

            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    desc = metric.description if metric.description else None
                    unit = metric.unit if metric.unit else None

                    for point in metric_points(metric):
                        identity.sanitize_attributes(point.attributes)

                        hits: list[str] = []
                        phi.scan_json_value(
                            {"name": metric.name, "attributes": point.attributes}, hits
                        )
                        phi_flags = apply_backstop_or_abort(self.state, hits, context)

                        if self.state.pool:
                            await db.insert_otel_metric(
                                self.state.pool,
                                uuid4(),
                                agent_id,
                                metric.name,
                                desc,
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
    def __init__(self, state: Any) -> None:
        self.state = state

    async def Export(
        self,
        request: logs_service_pb2.ExportLogsServiceRequest,
        context: grpc.aio.ServicerContext,
    ) -> logs_service_pb2.ExportLogsServiceResponse:
        await check_otlp_auth(self.state, context)

        for resource_logs in request.resource_logs:
            agent_id = extract_agent_id(resource_logs.resource)
            if not agent_id:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    f"resource missing required '{AGENT_ID_ATTRIBUTE_KEY}' attribute",
                )

            await check_otlp_rate_limit(self.state, agent_id, context)

            for scope_logs in resource_logs.scope_logs:
                for record in scope_logs.log_records:
                    attributes = kv_list_to_json(record.attributes)
                    identity.sanitize_attributes(attributes)

                    raw_body = any_value_to_json(record.body) if record.HasField("body") else None
                    body = str(raw_body) if raw_body is not None else None

                    hits: list[str] = []
                    phi.scan_json_value({"body": body, "attributes": attributes}, hits)
                    phi_flags = apply_backstop_or_abort(self.state, hits, context)

                    event_name = (
                        record.event_name
                        if record.event_name
                        else attributes.get("event.name")
                    )

                    time_val = (
                        nanos_to_datetime(record.time_unix_nano)
                        if record.time_unix_nano > 0
                        else nanos_to_datetime(record.observed_time_unix_nano)
                    )

                    if self.state.pool:
                        await db.insert_otel_log(
                            self.state.pool,
                            uuid4(),
                            agent_id,
                            event_name,
                            record.severity_text or None,
                            record.severity_number if record.severity_number != 0 else None,
                            body,
                            attributes,
                            hex_id_or_none(record.trace_id),
                            hex_id_or_none(record.span_id),
                            time_val,
                            EVIDENCE_TIER_UNSIGNED_VENDOR,
                            phi_flags,
                        )

        return logs_service_pb2.ExportLogsServiceResponse()


def create_otlp_server(
    state: Any,
    port: int = 4317,
    *,
    host: str = "[::]",
    tls_cert_file: str | None = None,
    tls_key_file: str | None = None,
) -> grpc.aio.Server:
    # Validate transport before constructing anything: fail closed, fast.
    if bool(tls_cert_file) != bool(tls_key_file):
        raise ValueError("OTLP_TLS_CERT_FILE and OTLP_TLS_KEY_FILE must be set together")
    if not tls_cert_file:
        from integrity_oracle.transport_security import is_production_env

        if is_production_env() and host.strip("[]") not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError(
                "refusing plaintext OTLP/gRPC on a non-loopback bind in production; "
                "set OTLP_TLS_CERT_FILE/OTLP_TLS_KEY_FILE or bind loopback behind a TLS proxy"
            )
    server = grpc.aio.server()
    trace_service_pb2_grpc.add_TraceServiceServicer_to_server(
        OtlpTraceService(state), server
    )
    metrics_service_pb2_grpc.add_MetricsServiceServicer_to_server(
        OtlpMetricsService(state), server
    )
    logs_service_pb2_grpc.add_LogsServiceServicer_to_server(
        OtlpLogsService(state), server
    )
    if tls_cert_file and tls_key_file:
        from pathlib import Path

        credentials = grpc.ssl_server_credentials(
            [(Path(tls_key_file).read_bytes(), Path(tls_cert_file).read_bytes())]
        )
        server.add_secure_port(f"{host}:{port}", credentials)
    else:
        server.add_insecure_port(f"{host}:{port}")
    return server


async def run_otlp_grpc_server(
    addr: str,
    db_pool: Any,
    config: Any,
    rate_limiter: Any = None,
    stream_broadcaster: Any = None,
) -> None:
    """Runs the OTLP gRPC server until cancelled."""
    from integrity_oracle.state import AppState

    port = 4317
    host = "[::]"
    if ":" in addr:
        try:
            port = int(addr.split(":")[-1])
            host = addr.rsplit(":", 1)[0] or "[::]"
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
        except ValueError:
            pass

    state = AppState(
        db_pool=db_pool,
        config=config,
        rate_limiter=rate_limiter,
        stream_broadcaster=stream_broadcaster,
    )
    server = create_otlp_server(
        state, port=port, host=host,
        tls_cert_file=getattr(config, "otlp_tls_cert_file", None),
        tls_key_file=getattr(config, "otlp_tls_key_file", None),
    )
    await server.start()
    try:
        await server.wait_for_termination()
    finally:
        await server.stop(grace=1.0)
