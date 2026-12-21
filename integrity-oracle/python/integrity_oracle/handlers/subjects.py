"""Identity v2 subject routes: challenge, register, resolve, rotate.

Four routes, no registrar, no gas:

  POST /v1/subject/challenge       issue a single-use nonce for one audience
  POST /v1/subject/register        accept a signed identity.register envelope
  GET  /v1/subject/{subject}       resolve a subject to its key document
  POST /v1/subject/{subject}/rotate apply a signed identity.rotate envelope

The ordering in register/rotate is deliberate and shared: verify the envelope
(signature, time window, key policy, body binding) first, then consume the nonce.
An invalid envelope must never burn a nonce, or an unauthenticated caller could
deny service to a legitimate registration by guessing its nonce.
"""
from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field

from integrity_oracle import ontology_guard, subjects as subject_store
from integrity_oracle.error import (
    BadRequestError,
    IdentityConflictError,
    ProofRejectedError,
    SubjectNonceReplayError,
    SubjectNotFoundError,
)
from integrity_oracle.state import AppState, get_state
from integrity_sdk.identity import (
    DocumentError,
    EnvelopeError,
    IdentityDocument,
    NonceReplayed,
    RegistrationError,
    build_registration_envelope,  # re-exported for callers/tests
    verify_registration,
)
from integrity_sdk.identity.registration import REGISTER_AUDIENCE, REGISTER_TYPE

router = APIRouter(tags=["subject"])

CHALLENGE_TTL_SECS = 120


def store_for(state: AppState) -> subject_store.SubjectStore:
    """Return the configured store, defaulting to Postgres on the shared pool."""
    existing = getattr(state, "subject_store", None)
    if existing is not None:
        return existing
    return subject_store.PostgresSubjectStore(state.pool)


class ChallengeRequest(BaseModel):
    subject: str | None = None
    audience: str = REGISTER_AUDIENCE
    ttl_secs: int = CHALLENGE_TTL_SECS


class ChallengeResponse(BaseModel):
    nonce: str
    audience: str
    issued_at: int
    expires_at: int


class EnvelopeRequest(BaseModel):
    envelope: dict[str, Any]


class SubjectResponse(BaseModel):
    subject: str
    version: int
    guardian: str | None = None
    memory_root: str
    memory_epoch: int
    document: dict[str, Any]
    tenant_id: str | None = None


@router.post("/v1/subject/challenge", response_model=ChallengeResponse, tags=["subject"])
async def issue_challenge(
    req: ChallengeRequest,
    state: AppState = Depends(get_state),
) -> ChallengeResponse:
    """Issue a single-use nonce. The Oracle creates it, so it is the only thing that can spend it."""
    if not req.audience:
        raise BadRequestError("audience is required")
    ttl = int(req.ttl_secs)
    if ttl <= 0 or ttl > 600:
        raise BadRequestError("ttl_secs must be between 1 and 600")
    issued_at = int(time.time())
    expires_at = issued_at + ttl
    nonce = subject_store.new_nonce()
    await store_for(state).issue_nonce(
        nonce=nonce, subject=req.subject, audience=req.audience, expires_at=expires_at
    )
    return ChallengeResponse(
        nonce=nonce, audience=req.audience, issued_at=issued_at, expires_at=expires_at
    )


@router.post(
    "/v1/subject/register",
    response_model=SubjectResponse,
    tags=["subject"],
)
async def register_subject(
    req: EnvelopeRequest,
    response: Response,
    state: AppState = Depends(get_state),
) -> SubjectResponse:
    """Register a subject. Open to anyone whose agent can commit to its own memory."""
    try:
        result = verify_registration(req.envelope, audience=REGISTER_AUDIENCE)
    except NonceReplayed as exc:
        raise SubjectNonceReplayError(str(exc)) from exc
    except (RegistrationError, EnvelopeError, DocumentError) as exc:
        raise ProofRejectedError(str(exc)) from exc

    store = store_for(state)
    record = {
        "subject": result.subject,
        "document": result.document.to_dict(),
        "version": 1,
        "guardian": result.guardian,
        "memory_root": result.memory_root,
        "memory_epoch": result.memory_epoch,
        "tenant_id": result.tenant_id,
    }

    # v0.7 identity gate: when a tenant is declared, the subject must project to
    # one canonical DID, one display name and exactly that tenant (and nothing
    # else). A tenant-less registration skips the gate rather than inventing one.
    ontology_guard.validate_agent_registration(
        did=result.subject,
        display_name=result.subject,
        tenant_id=result.tenant_id,
    )

    existing = await store.get(result.subject)
    if existing is not None:
        if existing["document"] == record["document"]:
            # Idempotent re-registration of the identical document: no nonce spent.
            return SubjectResponse(**existing)
        raise IdentityConflictError(
            f"subject {result.subject} is already registered with a different document; "
            "use POST /v1/subject/{subject}/rotate to change keys"
        )

    # Consume the nonce before persisting. If two callers race with the same nonce, only
    # one tree survives; if the insert then fails, the nonce is simply spent and the caller
    # retries with a fresh challenge. The reverse order would persist a subject before the
    # nonce was proven unspent.
    if not await store.consume_nonce(
        nonce=req.envelope["nonce"], subject=result.subject, audience=REGISTER_AUDIENCE
    ):
        raise SubjectNonceReplayError(
            "registration nonce is unknown, expired, issued for another audience, or already used"
        )

    if not await store.insert(record):
        raise IdentityConflictError(f"subject {result.subject} was registered concurrently")

    response.status_code = status.HTTP_201_CREATED
    return SubjectResponse(**record)


@router.get("/v1/subject/{subject}", response_model=SubjectResponse, tags=["subject"])
async def resolve_subject(
    subject: str,
    state: AppState = Depends(get_state),
) -> SubjectResponse:
    """Resolve a subject identifier to its current key document."""
    record = await store_for(state).get(subject)
    if record is None:
        raise SubjectNotFoundError(subject)
    return SubjectResponse(**record)


@router.post("/v1/subject/{subject}/rotate", response_model=SubjectResponse, tags=["subject"])
async def rotate_subject(
    subject: str,
    req: EnvelopeRequest,
    state: AppState = Depends(get_state),
) -> SubjectResponse:
    """Apply a signed key rotation, refusing stale updates and orphaned subjects."""
    store = store_for(state)
    existing = await store.get(subject)
    if existing is None:
        raise SubjectNotFoundError(subject)

    try:
        document = IdentityDocument.from_dict(existing["document"])
        rotated = document.apply_update(req.envelope, require_nonce=False)
    except NonceReplayed as exc:
        raise SubjectNonceReplayError(str(exc)) from exc
    except (EnvelopeError, DocumentError) as exc:
        raise ProofRejectedError(str(exc)) from exc

    record = {
        "subject": subject,
        "document": rotated.to_dict(),
        "version": rotated.version,
        "guardian": existing.get("guardian"),
        "memory_root": existing["memory_root"],
        "memory_epoch": existing["memory_epoch"],
        "tenant_id": existing.get("tenant_id"),
    }
    # Consume before persisting, matching register and the Rust oracle: a rotation
    # naming an unknown/expired/replayed nonce must leave the stored document
    # untouched. (This previously replaced first and consumed after, so a bad-nonce
    # rotation mutated the document and then returned 409.)
    if not await store.consume_nonce(
        nonce=req.envelope["nonce"], subject=subject, audience="integrity:identity-document"
    ):
        raise SubjectNonceReplayError(
            "rotation nonce is unknown, expired, issued for another audience, or already used"
        )
    if not await store.replace(record, expected_version=int(existing["version"])):
        raise IdentityConflictError(
            "subject changed while this rotation was being applied; retry with a fresh document"
        )
    return SubjectResponse(**record)
