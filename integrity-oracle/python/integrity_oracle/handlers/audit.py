"""FastAPI handlers for audit logs, join queries, and memory anchors."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from integrity_oracle.db import (
    get_agent,
    get_memory_anchors,
    get_memory_profile_agent,
    insert_audit_entry,
    insert_memory_anchor,
    join_audit_intent,
    join_audit_invocation,
    query_audit_entries,
    upsert_memory_profile,
)
from integrity_oracle.state import AppState, get_state

router = APIRouter(tags=["audit"])


class AuditIngestRequest(BaseModel):
    did: str
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    intent_hash: str | None = None
    invocation_id: str | None = None
    signature: str | None = None


class MemoryProfileRequest(BaseModel):
    did: str
    profile: dict[str, Any] = Field(default_factory=dict)


class MemoryAnchorRequest(BaseModel):
    did: str
    merkle_root: str
    leaf_count: int
    metadata: dict[str, Any] = Field(default_factory=dict)


@router.post("/api/v1/audit/log")
@router.post("/v1/audit/ingest")
async def ingest_audit_log(
    req: AuditIngestRequest,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    agent = await get_agent(state.db_pool, req.did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    rec_id = await insert_audit_entry(
        state.db_pool,
        req.did,
        req.event_type,
        req.payload,
        intent_hash=req.intent_hash,
        invocation_id=req.invocation_id,
    )
    return {"status": "ok", "id": rec_id}


@router.post("/api/v1/audit/effect")
@router.post("/v1/audit/effect")
async def submit_audit_effect(
    req: AuditIngestRequest,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    return await ingest_audit_log(req, state)


@router.get("/api/v1/audit/invocation/{invocation_id}")
@router.get("/v1/audit/invocation/{invocation_id}")
async def get_audit_invocation_join(
    invocation_id: str,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    entries = await join_audit_invocation(state.db_pool, invocation_id)
    return {"invocation_id": invocation_id, "entries": [e.to_dict() for e in entries]}


@router.get("/api/v1/audit/intent/{intent_hash}")
@router.get("/v1/audit/intent/{intent_hash}")
async def get_audit_intent_join(
    intent_hash: str,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    entries = await join_audit_intent(state.db_pool, intent_hash)
    return {"intent_hash": intent_hash, "entries": [e.to_dict() for e in entries]}


@router.get("/api/v1/audit/log")
@router.get("/v1/audit-log")
async def get_audit_log(
    did: str | None = None,
    limit: int = Query(default=100, ge=1, le=1000),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    entries = await query_audit_entries(state.db_pool, did, limit)
    return {"entries": [e.to_dict() for e in entries]}


@router.post("/api/v1/memory/profile")
@router.post("/v1/memory/profile")
async def register_memory_profile(
    req: MemoryProfileRequest,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    agent = await get_agent(state.db_pool, req.did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    profile_id = req.profile.get("profile_id", f"profile-{req.did}")
    await upsert_memory_profile(state.db_pool, profile_id, req.did)
    owner = await get_memory_profile_agent(state.db_pool, profile_id)
    if owner != req.did:
        raise HTTPException(status_code=409, detail={"error": "Memory profile owned by different agent"})

    return {"status": "ok", "did": req.did, "profile_id": profile_id}


@router.post("/api/v1/memory/anchor")
@router.post("/v1/memory/anchor")
async def create_memory_anchor(
    req: MemoryAnchorRequest,
    profile_id: str = "default",
    session_id: str = "default",
    idempotency_key: str = "",
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    agent = await get_agent(state.db_pool, req.did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    idkey = idempotency_key or f"{req.did}-{req.merkle_root}"
    row, same = await insert_memory_anchor(
        state.db_pool,
        profile_id,
        req.did,
        session_id,
        req.merkle_root,
        req.leaf_count,
        idkey,
        req.metadata,
    )
    return {"status": "ok", "id": str(row.id), "merkle_root": req.merkle_root, "idempotent": same}


@router.get("/api/v1/memory/anchors/{did}")
@router.get("/v1/memory/anchor")
async def get_memory_anchors_list(
    profile_id: str = "default",
    limit: int = Query(default=50, ge=1, le=500),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    anchors = await get_memory_anchors(state.db_pool, profile_id, limit)
    return {"profile_id": profile_id, "anchors": [a.to_dict() for a in anchors]}
