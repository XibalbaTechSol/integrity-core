"""FastAPI handlers for Shield policy tokens, observation ingestion, and unregistered agents."""

from __future__ import annotations

import hmac
import json
import time
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from integrity_oracle.db import get_agent, insert_audit_entry, query_audit_entries
from integrity_oracle.state import AppState, get_state

router = APIRouter(tags=["shield"])


class ShieldPolicyTokenRequest(BaseModel):
    did: str
    scopes: list[str] = Field(default_factory=list)
    ttl_seconds: int = 3600


class ShieldObservationRequest(BaseModel):
    agent_id: str
    action: str
    status: str
    details: dict[str, Any] = Field(default_factory=dict)
    timestamp: int | None = None


@router.post("/api/v1/shield/token")
@router.post("/v1/shield/policy-token")
async def create_shield_policy_token(
    req: ShieldPolicyTokenRequest,
    state: AppState = Depends(get_state),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    # Fail closed: minting a policy token requires the internal API key, and
    # there is no default signing secret. Without ORACLE_API_KEY configured
    # this endpoint is disabled, never forgeable with a known string.
    expected = state.config.oracle_api_key
    if not isinstance(expected, str) or not expected:
        raise HTTPException(status_code=503, detail={"error": "shield policy tokens are not configured"})
    supplied = authorization or ""
    if not (hmac.compare_digest(supplied, expected) or hmac.compare_digest(supplied, f"Bearer {expected}")):
        raise HTTPException(status_code=401, detail={"error": "unauthorized"})
    agent = await get_agent(state.db_pool, req.did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    now = int(time.time())
    exp = now + max(30, min(req.ttl_seconds, 900))
    payload = {
        "did": req.did,
        "scopes": req.scopes,
        "iat": now,
        "exp": exp,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    secret = expected.encode("utf-8")
    sig = hmac.new(secret, payload_bytes, "sha256").hexdigest()
    token = f"{payload_bytes.hex()}.{sig}"

    return {
        "did": req.did,
        "token": token,
        "expires_at": exp,
        "scopes": req.scopes,
    }


@router.post("/api/v1/shield/observe")
@router.post("/v1/shield/observation")
async def ingest_shield_observation(
    req: ShieldObservationRequest,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    # Record observation in audit ledger
    rec_id = await insert_audit_entry(
        state.db_pool,
        req.agent_id,
        f"shield_observation_{req.action}",
        {
            "action": req.action,
            "status": req.status,
            "details": req.details,
            "timestamp": req.timestamp or int(time.time()),
        },
    )
    return {"status": "recorded", "id": rec_id, "agent_id": req.agent_id}


@router.get("/api/v1/shield/unregistered")
@router.get("/v1/shield/unregistered-agents")
async def get_unregistered_agents(
    limit: int = Query(default=100, ge=1, le=1000),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    # Query shield observation entries where agent is unregistered
    entries = await query_audit_entries(state.db_pool, limit=limit)
    unregistered: list[dict[str, Any]] = []
    seen = set()

    for entry in entries:
        if entry.event_type.startswith("shield_observation") and entry.agent_did not in seen:
            agent = await get_agent(state.db_pool, entry.agent_did)
            if not agent:
                seen.add(entry.agent_did)
                unregistered.append({
                    "agent_id": entry.agent_did,
                    "last_seen": entry.created_at.isoformat() if hasattr(entry.created_at, "isoformat") else str(entry.created_at),
                    "details": entry.payload,
                })

    return {"unregistered_agents": unregistered}
