"""FastAPI handlers for telemetry ingestion, history, and OTLP querying."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from integrity_oracle.crypto import verify_did_signature
from integrity_oracle.db import (
    agent_cost_usage,
    agent_token_usage,
    count_ais_axis_zeroes,
    get_agent,
    get_otel_spans_for_trace,
    get_recent_root_spans,
    get_recent_spans_flat,
    get_recent_telemetry,
    insert_telemetry_event,
    otel_volume_buckets,
    recent_otel_logs,
)
from integrity_oracle.phi import (
    PhiBackstopMode,
    PhiBackstopRejected,
    apply_backstop,
    scan_json_value,
    scan_text,
)
from integrity_oracle.trace_tree import build_tree
from integrity_oracle.state import AppState, get_state

router = APIRouter(tags=["telemetry"])


class TelemetryIngestPayload(BaseModel):
    did: str
    telemetry_type: str = "generic"
    data: dict[str, Any] = Field(default_factory=dict)
    signature: str = ""
    timestamp: int | None = None


@router.post("/api/v1/telemetry")
@router.post("/v1/telemetry/ingest")
async def ingest_telemetry(
    req: TelemetryIngestPayload,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    # Check rate limit
    if state.rate_limiter:
        window = int(datetime.now(timezone.utc).timestamp()) // 60
        hits = await state.rate_limiter.hit(f"ratelimit:telemetry:{req.did}", window)
        if hits > state.config.telemetry_rate_limit_per_minute:
            raise HTTPException(status_code=429, detail={"error": "Rate limit exceeded"})

    # Check agent exists
    agent = await get_agent(state.db_pool, req.did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    # PHI backstop scanning
    hits: list[str] = []
    scan_json_value(req.data, hits)
    mode = state.config.phi_backstop_mode
    try:
        phi_flags = apply_backstop(mode, hits)
    except PhiBackstopRejected as e:
        raise HTTPException(
            status_code=400,
            detail={"error": f"Telemetry contains unredacted PHI: {e.categories}"},
        )

    # Signature verification if signature provided
    if req.signature:
        try:
            from integrity_oracle.crypto import canonical_json_bytes
            data_bytes = canonical_json_bytes(req.data)
            verify_did_signature(req.did, data_bytes, req.signature)
        except Exception as exc:
            raise HTTPException(status_code=400, detail={"error": f"Invalid signature: {exc}"})

    record_id = await insert_telemetry_event(
        state.db_pool,
        agent_id=req.did,
        nonce=1,
        performance_variance=0.05,
        hgi_raw=0.95,
        gpu_hours_verified=1.0,
        flagged=False,
        zk_verified=True,
        leaf_hash=b"\x00" * 32,
        payload=req.data,
    )

    # Publish to SSE stream broadcaster if present
    if state.stream_broadcaster:
        await state.stream_broadcaster.publish({
            "event": "telemetry",
            "did": req.did,
            "id": str(record_id),
            "type": req.telemetry_type,
        })

    return {"status": "ok", "id": str(record_id)}


@router.get("/api/v1/telemetry/{did}")
@router.get("/v1/agent/{did}/telemetry")
async def get_telemetry_history(
    did: str,
    limit: int = Query(default=100, ge=1, le=1000),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    records = await get_recent_telemetry(state.db_pool, did, limit)
    return {"did": did, "records": [r.to_dict() for r in records]}


@router.get("/api/v1/telemetry/volume")
@router.get("/v1/agent/{did}/telemetry/volume")
async def get_telemetry_volume(
    did: str | None = None,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    buckets = await otel_volume_buckets(state.db_pool)
    return {"volume": buckets}


@router.get("/api/v1/otel/volume")
@router.get("/v1/agent/{did}/otel/volume")
async def get_otel_volume(
    did: str | None = None,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    buckets = await otel_volume_buckets(state.db_pool)
    return {"volume": buckets}


@router.get("/api/v1/agents/{did}/usage")
@router.get("/v1/agent/{did}/usage")
async def get_agent_usage(
    did: str,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    tokens = await agent_token_usage(state.db_pool, did)
    cost = await agent_cost_usage(state.db_pool, did)
    return {"did": did, "total_tokens": tokens, "total_cost_usd": cost}


@router.get("/api/v1/agents/{did}/events")
@router.get("/v1/agent/{did}/events")
async def get_agent_events(
    did: str,
    limit: int = Query(default=100, ge=1, le=1000),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    logs = await recent_otel_logs(state.db_pool, did, limit)
    return {"did": did, "events": [l.to_dict() for l in logs]}


@router.get("/api/v1/traces/recent")
@router.get("/v1/agent/{did}/otel/traces")
async def get_recent_traces(
    did: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    roots = await get_recent_root_spans(state.db_pool, limit)
    return {"traces": [r.to_dict() for r in roots]}


@router.get("/api/v1/traces")
@router.get("/v1/agent/{did}/traces")
async def get_traces(
    did: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    spans = await get_recent_spans_flat(state.db_pool, limit)
    return {"spans": [s.to_dict() for s in spans]}


@router.get("/api/v1/traces/{trace_id}")
@router.get("/v1/traces/{trace_id}")
async def get_trace_tree(
    trace_id: str,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    spans_raw = await get_otel_spans_for_trace(state.db_pool, trace_id)
    if not spans_raw:
        raise HTTPException(status_code=404, detail={"error": "Trace not found"})

    tree = build_tree(spans_raw)
    return {"trace_id": trace_id, "roots": [r.__dict__ for r in tree.roots], "total_spans": tree.total_spans}
