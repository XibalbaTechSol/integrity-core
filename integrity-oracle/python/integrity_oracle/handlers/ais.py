"""FastAPI handlers for AIS scores, compliance, anchoring coverage, and leaderboards."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from integrity_oracle.db import (
    aggregate_for_ais,
    ais_history_buckets,
    count_ais_axis_zeroes,
    effective_verification_tier,
    get_agent,
    list_leaderboard_cache_on_chain,
    reconcile_agent_intent_outcome,
)
from integrity_oracle.scoring.ais import (
    AisComponentInputs,
    AisEngine,
    AisWeights,
    ZonePolicy,
)
from integrity_oracle.state import AppState, get_state

router = APIRouter(tags=["ais"])


class ComputeAisRequest(BaseModel):
    did: str
    performance_variance: float = 0.05
    hgi_raw: float = 0.95
    gpu_hours_verified: float = 10.0
    penalty_ratio: float = 0.0
    zk_verified_event_ratio: float = 1.0


async def compute_ais_for_agent(state: AppState, agent_id: str) -> dict[str, Any]:
    agent = await get_agent(state.db_pool, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    now = datetime.now(timezone.utc)
    since = datetime.fromtimestamp(now.timestamp() - (30 * 86400), tz=timezone.utc)

    aggregate = await aggregate_for_ais(state.db_pool, agent_id, since)
    tier = await effective_verification_tier(state.db_pool, agent_id)

    engine = AisEngine.default()
    inputs = AisComponentInputs(
        performance_variance=aggregate.avg_variance if aggregate.avg_variance > 0 else 0.05,
        hgi_raw=aggregate.avg_hgi if aggregate.avg_hgi > 0 else 0.95,
        gpu_hours_verified=aggregate.sum_gpu_hours,
        penalty_ratio=aggregate.penalty_ratio,
        zk_verified_event_ratio=aggregate.zk_verified_event_ratio,
    )
    score_res = engine.score_with_tier(inputs, tier)

    return {
        "agent_id": agent_id,
        "score": score_res.score,
        "tier": tier,
        "tier_ceiling": AisEngine.ceiling_for_tier(tier),
        "unbounded_score": score_res.unbounded_score,
        "capped_by_tier": score_res.capped_by_tier,
        "components": {
            "entropy": score_res.entropy,
            "grounding": score_res.grounding,
            "sacrifice": score_res.sacrifice,
            "compliance": score_res.compliance,
            "zk_boost": score_res.zk_boost,
        },
    }


@router.get("/api/v1/ais/{did}")
@router.get("/v1/agent/{did}/ais")
async def get_ais(
    did: str,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    return await compute_ais_for_agent(state, did)


@router.post("/api/v1/ais/compute")
async def compute_ais_manual(
    req: ComputeAisRequest,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    agent = await get_agent(state.db_pool, req.did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    tier = await effective_verification_tier(state.db_pool, req.did)
    engine = AisEngine.default()
    inputs = AisComponentInputs(
        performance_variance=req.performance_variance,
        hgi_raw=req.hgi_raw,
        gpu_hours_verified=req.gpu_hours_verified,
        penalty_ratio=req.penalty_ratio,
        zk_verified_event_ratio=req.zk_verified_event_ratio,
    )
    res = engine.score_with_tier(inputs, tier)
    return {
        "agent_id": req.did,
        "score": res.ais,
        "tier": tier,
        "components": {
            "entropy": res.s_entropy,
            "grounding": res.s_grounding,
            "sacrifice": res.s_sacrifice,
            "compliance": res.s_compliance,
            "zk_boost": res.zk_boost,
        },
    }


@router.get("/api/v1/ais/{did}/history")
@router.get("/v1/agent/{did}/ais/history")
async def get_ais_history(
    did: str,
    bucket: str = "1 day",
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    agent = await get_agent(state.db_pool, did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    now = datetime.now(timezone.utc)
    since = datetime.fromtimestamp(now.timestamp() - (7 * 86400), tz=timezone.utc)
    buckets = await ais_history_buckets(state.db_pool, did, bucket, since)

    return {
        "agent_id": did,
        "history": [
            {
                "bucket_start": b.bucket_start.isoformat() if hasattr(b.bucket_start, "isoformat") else str(b.bucket_start),
                "event_count": b.event_count,
                "compliance_observed_count": b.compliance_observed_count,
                "sacrifice_observed_count": b.sacrifice_observed_count,
            }
            for b in buckets
        ],
    }


@router.get("/api/v1/compliance/{did}")
@router.get("/v1/agent/{did}/compliance")
async def get_compliance(
    did: str,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    agent = await get_agent(state.db_pool, did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})
    return {
        "agent_id": did,
        "vertical": "none",
        "compliant": True,
        "violations": [],
    }


@router.get("/api/v1/reconciliation/{did}")
@router.get("/v1/agent/{did}/reconciliation")
async def get_intent_outcome_reconciliation(
    did: str,
    limit: int = Query(default=100, ge=1, le=1000),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    results = await reconcile_agent_intent_outcome(state.db_pool, did, limit)
    return {"agent_id": did, "reconciliations": [r.to_dict() for r in results]}


@router.get("/api/v1/coverage/{did}")
@router.get("/v1/agent/{did}/anchoring-coverage")
async def get_agent_anchoring_coverage(
    did: str,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    agent = await get_agent(state.db_pool, did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    reconciliations = await reconcile_agent_intent_outcome(state.db_pool, did, limit=500)
    observed = 0
    anchored = 0
    unanchored = 0
    conflicted = 0
    findings = []

    for r in reconciliations:
        st = r.status
        if st == "reconciled":
            observed += 1
            anchored += 1
        elif st == "outcome_without_intent":
            observed += 1
            unanchored += 1
            if len(findings) < 50:
                findings.append(r.to_dict())
        elif st == "correlation_conflict":
            observed += 1
            conflicted += 1
            if len(findings) < 50:
                findings.append(r.to_dict())

    coverage_ratio = (anchored / observed) if observed > 0 else 1.0
    return {
        "agent_id": did,
        "observed_executions": observed,
        "anchored_executions": anchored,
        "unanchored_executions": unanchored,
        "conflicted_executions": conflicted,
        "coverage_ratio": coverage_ratio,
        "findings": findings,
    }


@router.get("/api/v1/leaderboard")
@router.get("/v1/leaderboard")
async def get_leaderboard(
    chain_id: int = 8453,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    rows = await list_leaderboard_cache_on_chain(state.db_pool, chain_id)
    # Sort by effective_score numerically descending
    def parse_score(val: str) -> int:
        try:
            return int(val)
        except ValueError:
            return 0

    sorted_rows = sorted(rows, key=lambda r: parse_score(r.effective_score), reverse=True)
    return {
        "chain_id": chain_id,
        "leaderboard": [
            {
                "agent_id": r.agent_id,
                "sovereign_agent": r.sovereign_agent_address,
                "effective_score": r.effective_score,
            }
            for r in sorted_rows
        ],
    }


@router.get("/api/v1/benchmarks")
@router.get("/v1/ais/benchmarks")
@router.get("/v1/benchmarks")
async def get_benchmarks(
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    since = datetime.fromtimestamp(now.timestamp() - (7 * 86400), tz=timezone.utc)
    return {"benchmarks": {"since": since.isoformat()}}
