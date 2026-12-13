"""XNS (Xibalba Name Service) availability, resolution, and claim handlers."""

from __future__ import annotations

import time
from typing import Any, Optional
from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel

from integrity_oracle import db
from integrity_oracle.error import (
    BadRequestError,
    ClaimProofRejectedError,
    HandleNotFoundError,
    HandleTakenError,
    IdentityConflictError,
)
from integrity_oracle.offchain_registration import (
    BadSignatureError,
    DidKeyMismatchError,
    MalformedDidError,
    MalformedPubkeyError,
    MalformedSignatureError,
    ProofError,
    StaleError,
    verify_xns_claim_modular_proof,
    verify_xns_claim_proof,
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
    # agent_id is a did:integrity:<fingerprint> whose key signs the claim proof.
    agent_id: str
    handle: str
    # One of ed25519_pubkey_hex / pubkey_multibase is required, plus timestamp and
    # signature over the integrity.xns.claim.v1 canonical statement. Optional in the
    # schema so a missing proof is a 401, not a 422 (mirrors the Rust oracle).
    ed25519_pubkey_hex: Optional[str] = None
    pubkey_multibase: Optional[str] = None
    timestamp: Optional[int] = None
    signature: Optional[str] = None


def verify_xns_claim_request(req: ClaimXnsHandleRequest, now: int) -> None:
    """Authenticate a claim before any DB read/write (mirrors Rust
    `verify_xns_claim_request`): missing proof 401, malformed encoding 400,
    wrong signer / DID-key mismatch / stale timestamp 401."""

    def missing(what: str) -> ClaimProofRejectedError:
        return ClaimProofRejectedError(
            f"missing {what}: a signed integrity.xns.claim.v1 proof is required"
        )

    if req.timestamp is None:
        raise missing("timestamp")
    if not req.signature:
        raise missing("signature")
    try:
        if req.pubkey_multibase:
            verify_xns_claim_modular_proof(
                req.agent_id, req.handle, req.pubkey_multibase,
                req.timestamp, req.signature, now=now,
            )
        elif req.ed25519_pubkey_hex:
            verify_xns_claim_proof(
                req.agent_id, req.handle, req.ed25519_pubkey_hex,
                req.timestamp, req.signature, now=now,
            )
        else:
            raise missing("ed25519_pubkey_hex/pubkey_multibase")
    except (MalformedDidError, MalformedPubkeyError, MalformedSignatureError) as e:
        raise BadRequestError(str(e)) from e
    except (DidKeyMismatchError, BadSignatureError, StaleError) as e:
        raise ClaimProofRejectedError(str(e)) from e
    except ProofError as e:  # defensive: unknown proof failure still fails closed
        raise ClaimProofRejectedError(str(e)) from e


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
    verify_xns_claim_request(req, int(time.time()))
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
