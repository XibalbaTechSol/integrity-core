"""XNS (Xibalba Name Service) availability, resolution, and claim handlers."""

from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel

from integrity_oracle import db
from integrity_oracle.error import (
    BadRequestError,
    HandleNotFoundError,
    HandleTakenError,
    IdentityConflictError,
)
from integrity_oracle.handlers.agents import validate_xns_handle
from integrity_oracle.state import AppState, get_state

router = APIRouter(tags=["identity"])


class XnsAvailabilityDto(BaseModel):
    handle: str
    available: bool
    valid: bool
    directory_available: Optional[bool] = None
    onchain: Optional[str] = None
    suggestions: list[str] = []


class XnsHandleResolveDto(BaseModel):
    handle: str
    agent_id: str


class ClaimXnsHandleRequest(BaseModel):
    agent_id: str
    handle: str


class XnsHandleDto(BaseModel):
    agent_id: str
    handle: str


class XnsResolveDto(BaseModel):
    handle: str
    sovereign_agent: Optional[str] = None
    did: Optional[str] = None


@router.get("/v1/xns/available/{handle}", response_model=XnsAvailabilityDto)
async def xns_available_endpoint(
    handle: str = Path(..., description="Candidate XNS handle to check"),
    state: AppState = Depends(get_state),
) -> XnsAvailabilityDto:
    try:
        validate_xns_handle(handle)
        valid = True
    except BadRequestError:
        return XnsAvailabilityDto(
            handle=handle,
            available=False,
            valid=False,
            directory_available=None,
            onchain=None,
            suggestions=[],
        )

    directory_available = await db.xns_handle_available(state.pool, handle)
    suggestions: list[str] = []
    if not directory_available:
        for suffix in ["1", "2", "-agent", "-ai"]:
            cand = f"{handle}{suffix}"[:32]
            if await db.xns_handle_available(state.pool, cand):
                suggestions.append(cand)
                if len(suggestions) >= 3:
                    break

    return XnsAvailabilityDto(
        handle=handle,
        available=directory_available,
        valid=valid,
        directory_available=directory_available,
        onchain="free",
        suggestions=suggestions,
    )


@router.get("/v1/xns/handle/{handle}", response_model=XnsHandleResolveDto)
@router.get("/v1/xns/resolve/{handle}", response_model=XnsHandleResolveDto)
async def xns_resolve_endpoint(
    handle: str = Path(..., description="XNS handle to resolve"),
    state: AppState = Depends(get_state),
) -> XnsHandleResolveDto:
    agent_id = await db.resolve_xns_handle(state.pool, handle)
    if not agent_id:
        raise HandleNotFoundError(handle)
    return XnsHandleResolveDto(handle=handle, agent_id=agent_id)


@router.post("/v1/xns/claim", response_model=XnsHandleDto)
async def xns_claim_endpoint(
    req: ClaimXnsHandleRequest,
    state: AppState = Depends(get_state),
) -> XnsHandleDto:
    validate_xns_handle(req.handle)
    existing_for_agent = await db.get_xns_handle_for_agent(state.pool, req.agent_id)
    if existing_for_agent and existing_for_agent != req.handle:
        raise IdentityConflictError("agent already holds a different XNS handle")

    available = await db.xns_handle_available(state.pool, req.handle)
    if not available:
        holder = await db.resolve_xns_handle(state.pool, req.handle)
        if holder != req.agent_id:
            raise HandleTakenError(req.handle)

    await db.claim_xns_handle(state.pool, req.handle, req.agent_id)
    return XnsHandleDto(agent_id=req.agent_id, handle=req.handle)


@router.get("/v1/xns/resolve", response_model=XnsResolveDto)
async def get_xns_resolve_endpoint(
    handle: str = Query(..., description="XNS handle (e.g. @agent or agent)"),
    state: AppState = Depends(get_state),
) -> XnsResolveDto:
    clean_handle = handle.lstrip("@")
    agent_id = await db.resolve_xns_handle(state.pool, clean_handle)
    return XnsResolveDto(
        handle=clean_handle,
        sovereign_agent=None,
        did=agent_id,
    )
