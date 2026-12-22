"""Agent registration, identity resolution, ERC-8004, and on-chain attestation handlers."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from pydantic import BaseModel, Field

from integrity_oracle import db, onchain_registration, offchain_registration, ontology_guard, vc
from integrity_oracle.error import (
    AppError,
    BadRequestError,
    AgentNotFoundError,
    IdentityConflictError,
    HandleTakenError,
    ServiceUnavailableError,
    ProofRejectedError,
    RateLimitedError,
    ChainMismatchError,
)
from integrity_oracle.offchain_registration import (
    INVITE_TOKEN_HEADER,
    OffchainRegisterRequest,
    precheck_offchain_registration,
)
from integrity_oracle.state import AppState, get_state

logger = logging.getLogger(__name__)

router = APIRouter(tags=["agents"])

MAX_ATTESTATION_DEADLINE_SECS = 86400  # 24 hours


class OffchainRegisterResponse(BaseModel):
    agent_id: str
    verification_tier: int
    outcome: str
    handle: Optional[str] = None
    tenant_id: Optional[str] = None


class PrimitivesDto(BaseModel):
    sovereign_agent: str
    state_anchor: str
    reputation_registry: str
    slasher: str
    verifier_registry: str
    compliance_gate: str
    agent_profile: str


class OnchainRecordDto(BaseModel):
    agent_id: str
    chain_id: int
    registry_address: str
    pubkey: str
    guardian: str
    actor: Optional[str] = None
    domain_id: str
    uri: str
    registered_at: int
    retired_at: Optional[int] = None
    proof_kind: int
    synced_block: int
    synced_at: datetime
    settlement_eligible: bool = True


class AgentResponse(BaseModel):
    id: str
    verification_tier: int
    last_nonce: int
    created_at: datetime
    has_ed25519_key: bool
    has_eth_address: bool
    oracle_registered: bool
    primitives: Optional[PrimitivesDto] = None
    primitives_source: str
    did_document: Optional[dict[str, Any]] = None
    handle: Optional[str] = None
    onchain: Optional[OnchainRecordDto] = None
    settlement_eligible: bool = False


class AgentSummary(BaseModel):
    id: str
    controller: Optional[str] = None
    handle: Optional[str] = None
    name: Optional[str] = None
    verification_tier: int
    created_at: datetime
    erc8004_binding_status: Optional[str] = None
    tenant_id: Optional[str] = None


class RegisterAgentRequest(BaseModel):
    did: str
    handle: str
    ed25519_pubkey_hex: Optional[str] = None
    eth_address_hex: Optional[str] = None
    did_document: Optional[dict[str, Any]] = None
    primitives: dict[str, str]
    tenant_id: Optional[str] = None


class RegisterAgentResponse(BaseModel):
    agent_id: str
    verification_tier: int
    handle: str
    created_at: datetime
    tenant_id: Optional[str] = None


class OnchainAttestationRequest(BaseModel):
    guardian: str
    actor: Optional[str] = None
    domain_id: Optional[str] = None
    uri: str = ""
    deadline: int
    signature: str


class OnchainAttestationResponse(BaseModel):
    agent_id: str
    digest: str
    attestation: str
    attester: str
    proof_kind: int
    chain_id: int
    agent_registry: str
    pubkey: str
    guardian: str
    actor: str
    domain_id: str
    uri: str
    deadline: int


class LinkErc8004Request(BaseModel):
    token_id: int
    registry_address: str
    chain_id: int
    registration_uri: str = ""
    registration_sha256: Optional[str] = None
    nft_owner_address: Optional[str] = None
    agent_wallet_address: Optional[str] = None
    binding_status: str = "verified"


def validate_xns_handle(handle: str) -> None:
    if not (3 <= len(handle) <= 32):
        raise BadRequestError("xns handle must be 3-32 characters")
    if not handle[0].islower() or not handle[0].isalpha():
        raise BadRequestError("xns handle must start with a lowercase letter")
    valid_chars = set("abcdefghijklmnopqrstuvwxyz0123456789.-_")
    if not all(c in valid_chars for c in handle):
        raise BadRequestError(
            "xns handle may only contain lowercase letters, digits, '.', '-', '_'"
        )


async def check_onchain_rate_limit(state: AppState, action: str, agent_id: str) -> None:
    window = int(datetime.now(timezone.utc).timestamp()) // 60
    limit = state.config.registration_rate_limit_per_minute
    count = await state.rate_limiter.hit(f"ratelimit:onchain_{action}:{agent_id}", window)
    if count > limit:
        raise RateLimitedError()


def _client_ip(request: Request) -> str:
    """First X-Forwarded-For hop (Render proxy), validated as an IP; else the
    socket peer, else "unknown" (one shared bucket). Mirrors Rust `client_ip`."""
    import ipaddress

    forwarded = request.headers.get("x-forwarded-for", "")
    first = forwarded.split(",")[0].strip() if forwarded else ""
    if first:
        try:
            return str(ipaddress.ip_address(first))
        except ValueError:
            pass
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _log_registration_outcome(client_ip: str, user_agent: str, did: str, outcome: str, status: int) -> None:
    """One structured line per registration attempt, whatever the outcome.
    Never logs the invite token, signature, or DID document body."""
    logger.info(
        "offchain_registration event=offchain_registration client_ip=%s user_agent=%r did=%s outcome=%s status=%d",
        client_ip, user_agent[:200], did, outcome, status,
    )


def _registration_error_outcome(exc: AppError) -> tuple[str, int]:
    return {
        403: ("rejected_forbidden", 403),
        429: ("rejected_rate_limited", 429),
        401: ("rejected_proof", 401),
        400: ("rejected_bad_request", 400),
        409: ("rejected_conflict", 409),
        503: ("rejected_unavailable", 503),
    }.get(exc.status_code, ("error", exc.status_code))


@router.post("/v1/agent/register/offchain", response_model=OffchainRegisterResponse)
async def register_agent_offchain_endpoint(
    req: OffchainRegisterRequest,
    request: Request,
    state: AppState = Depends(get_state),
) -> OffchainRegisterResponse:
    client_ip = _client_ip(request)
    user_agent = request.headers.get("user-agent", "-")
    try:
        response = await _register_agent_offchain_inner(req, request, state, client_ip)
    except AppError as exc:
        outcome, status = _registration_error_outcome(exc)
        _log_registration_outcome(client_ip, user_agent, req.did, outcome, status)
        raise
    except Exception:
        _log_registration_outcome(client_ip, user_agent, req.did, "error", 500)
        raise
    _log_registration_outcome(
        client_ip, user_agent, req.did, response.outcome,
        201 if response.outcome == "created" else 200,
    )
    return response


async def _register_agent_offchain_inner(
    req: OffchainRegisterRequest,
    request: Request,
    state: AppState,
    client_ip: str,
) -> OffchainRegisterResponse:
    now_ts = int(datetime.now(timezone.utc).timestamp())
    config = state.config
    # isinstance guards: test doubles (MagicMock configs) must not silently
    # disable the gate or break the limiter comparisons.
    require_identity_doc = config.oracle_require_identity_doc
    if not isinstance(require_identity_doc, bool):
        require_identity_doc = True
    invite_digest = config.oracle_registration_invite_token_sha256
    if not isinstance(invite_digest, str):
        invite_digest = None
    per_ip_limit = config.registration_rate_limit_per_ip_per_minute
    if not isinstance(per_ip_limit, int) or isinstance(per_ip_limit, bool):
        per_ip_limit = 10
    pubkey = await precheck_offchain_registration(
        limiter=state.rate_limiter,
        limit_per_minute=state.config.registration_rate_limit_per_minute,
        req=req,
        now=now_ts,
        require_identity_doc=require_identity_doc,
        invite_token=request.headers.get(INVITE_TOKEN_HEADER),
        invite_token_sha256=invite_digest,
        client_ip=client_ip,
        per_ip_limit_per_minute=per_ip_limit,
    )

    if req.handle:
        validate_xns_handle(req.handle)

    tenant_id = ontology_guard.tenant_of(req.did_document, req.tenant_id)
    ontology_guard.validate_agent_registration(
        did=req.did,
        display_name=ontology_guard.display_name_of(
            did=req.did, handle=req.handle, document=req.did_document
        ),
        tenant_id=tenant_id,
        document=req.did_document,
    )
    did_document = ontology_guard.with_tenant(req.did_document, tenant_id)

    row, outcome = await db.register_agent_offchain(
        state.pool,
        req.did,
        pubkey,
        did_document,
        req.handle,
    )

    return OffchainRegisterResponse(
        agent_id=row.id,
        verification_tier=row.verification_tier,
        outcome=outcome,
        handle=req.handle,
        tenant_id=tenant_id,
    )


@router.post("/v1/agent/register", response_model=RegisterAgentResponse)
async def register_agent_legacy(
    req: RegisterAgentRequest,
    state: AppState = Depends(get_state),
) -> RegisterAgentResponse:
    validate_xns_handle(req.handle)
    if not req.ed25519_pubkey_hex and not req.eth_address_hex:
        raise BadRequestError("agent must supply at least one of ed25519_pubkey_hex / eth_address_hex")

    ed_bytes = bytes.fromhex(req.ed25519_pubkey_hex.removeprefix("0x")) if req.ed25519_pubkey_hex else None
    eth_addr = req.eth_address_hex.lower() if req.eth_address_hex else None

    # Check existence
    existing = await db.get_agent(state.pool, req.did)
    if existing:
        raise IdentityConflictError(f"agent {req.did} already registered")

    tenant_id = ontology_guard.tenant_of(req.did_document, req.tenant_id)
    ontology_guard.validate_agent_registration(
        did=req.did,
        display_name=ontology_guard.display_name_of(
            did=req.did, handle=req.handle, document=req.did_document
        ),
        tenant_id=tenant_id,
        document=req.did_document,
    )
    did_document = ontology_guard.with_tenant(req.did_document, tenant_id)

    row = await db.register_agent(
        state.pool,
        agent_id=req.did,
        ed25519_pubkey=ed_bytes,
        eth_address=eth_addr,
        verification_tier=1,
        did_document=did_document,
    )

    await db.claim_xns_handle(state.pool, req.handle, req.did)

    return RegisterAgentResponse(
        agent_id=row.id,
        verification_tier=row.verification_tier,
        handle=req.handle,
        created_at=row.created_at,
        tenant_id=tenant_id,
    )


@router.get("/v1/agent/{id}", response_model=AgentResponse)
async def get_agent_endpoint(
    id: str = Path(..., description="Agent DID"),
    state: AppState = Depends(get_state),
) -> AgentResponse:
    agent_row = await db.get_agent(state.pool, id)
    current_chain_id = state.chain.chain_id
    onchain_row = await db.get_agent_onchain_record(state.pool, id, current_chain_id)
    onchain_dto = (
        OnchainRecordDto(
            agent_id=onchain_row.agent_id,
            chain_id=onchain_row.chain_id,
            registry_address=onchain_row.registry_address,
            pubkey="0x" + onchain_row.pubkey.hex(),
            guardian=onchain_row.guardian,
            actor=onchain_row.actor,
            domain_id=onchain_row.domain_id,
            uri=onchain_row.uri,
            registered_at=onchain_row.registered_at,
            retired_at=onchain_row.retired_at,
            proof_kind=onchain_row.proof_kind,
            synced_block=onchain_row.synced_block,
            synced_at=onchain_row.synced_at,
            settlement_eligible=onchain_row.retired_at is None,
        )
        if onchain_row
        else None
    )

    handle = await db.get_xns_handle_for_agent(state.pool, id)

    if not agent_row and not onchain_dto:
        raise AgentNotFoundError(id)

    if not agent_row:
        return AgentResponse(
            id=id,
            verification_tier=0,
            last_nonce=0,
            created_at=datetime.now(timezone.utc),
            has_ed25519_key=False,
            has_eth_address=False,
            oracle_registered=False,
            primitives=None,
            primitives_source="unavailable",
            did_document=None,
            handle=handle,
            onchain=onchain_dto,
            settlement_eligible=onchain_dto.settlement_eligible if onchain_dto else False,
        )

    effective_tier = await db.effective_verification_tier(state.pool, id)

    return AgentResponse(
        id=agent_row.id,
        verification_tier=effective_tier,
        last_nonce=agent_row.last_nonce,
        created_at=agent_row.created_at,
        has_ed25519_key=agent_row.ed25519_pubkey is not None,
        has_eth_address=agent_row.eth_address is not None,
        oracle_registered=True,
        primitives=None,
        primitives_source="cache",
        did_document=agent_row.did_document,
        handle=handle,
        onchain=onchain_dto,
        settlement_eligible=onchain_dto.settlement_eligible if onchain_dto else True,
    )


def _agent_tenant(a: Any) -> str | None:
    return ontology_guard.tenant_of(getattr(a, "did_document", None))


@router.get("/v1/agents", response_model=list[AgentSummary])
async def list_agents_endpoint(
    tenant: Optional[str] = Query(None, description="Only agents registered into this tenant"),
    state: AppState = Depends(get_state),
) -> list[AgentSummary]:
    agents = await db.list_agents(state.pool)
    binding_statuses = await db.list_erc8004_binding_statuses(state.pool)
    result: list[AgentSummary] = []
    for a in agents:
        agent_tenant = _agent_tenant(a)
        if tenant is not None and agent_tenant != tenant:
            continue
        handle = await db.get_xns_handle_for_agent(state.pool, a.id)
        result.append(
            AgentSummary(
                id=a.id,
                controller=a.eth_address,
                handle=handle,
                name=None,
                verification_tier=a.verification_tier,
                created_at=a.created_at,
                erc8004_binding_status=binding_statuses.get(a.id),
                tenant_id=agent_tenant,
            )
        )
    return result


@router.get("/v1/agents/snapshot")
async def agent_directory_snapshot(
    tenant: Optional[str] = Query(None, description="Only agents registered into this tenant"),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    agents = [
        a for a in await db.list_agents(state.pool)
        if tenant is None or _agent_tenant(a) == tenant
    ]
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "tenant_id": tenant,
        "agent_count": len(agents),
        "agents": [
            {
                "id": a.id,
                "verification_tier": a.verification_tier,
                "created_at": a.created_at.isoformat(),
                "tenant_id": _agent_tenant(a),
            }
            for a in agents
        ],
    }


@router.post("/v1/agent/{id}/onchain/attestation", response_model=OnchainAttestationResponse)
async def onchain_attestation_endpoint(
    req: OnchainAttestationRequest,
    id: str = Path(..., description="Agent DID"),
    state: AppState = Depends(get_state),
) -> OnchainAttestationResponse:
    fingerprint = onchain_registration.fingerprint_of_did(id)
    if not fingerprint:
        raise BadRequestError("did must be 'did:integrity:' followed by 64 lowercase hex")

    await check_onchain_rate_limit(state, "attestation", id)

    attester = state.config.attester
    if not attester:
        raise ServiceUnavailableError("attester key is not configured on this Oracle")

    agent_registry = state.chain.agent_registry_address
    if not agent_registry:
        raise ServiceUnavailableError("AgentRegistry is not in this Oracle's deployments file")

    now = int(datetime.now(timezone.utc).timestamp())
    if req.deadline <= now or req.deadline > now + MAX_ATTESTATION_DEADLINE_SECS:
        raise BadRequestError(
            f"deadline must be in the future and at most {MAX_ATTESTATION_DEADLINE_SECS}s ahead"
        )

    row = await db.get_agent(state.pool, id)
    if not row or not row.ed25519_pubkey:
        raise AgentNotFoundError(f"{id} has no off-chain registration")

    pubkey = row.ed25519_pubkey
    if len(pubkey) != 32 or not onchain_registration.pubkey_matches_fingerprint(pubkey, fingerprint):
        raise IdentityConflictError("the off-chain ed25519 key does not match the DID")

    fields = onchain_registration.RegisterFields(
        pubkey=pubkey,
        guardian=req.guardian,
        actor=req.actor,
        domain_id=req.domain_id,
        uri=req.uri,
        deadline=req.deadline,
    )
    digest = onchain_registration.register_digest(state.chain.chain_id, agent_registry, fields)
    onchain_registration.verify_agent_signature(pubkey, digest, req.signature)
    attestation_bytes = onchain_registration.attest(attester, digest)

    return OnchainAttestationResponse(
        agent_id=id,
        digest="0x" + digest.hex(),
        attestation="0x" + attestation_bytes.hex(),
        attester=attester.address,
        proof_kind=onchain_registration.PROOF_KIND_ATTESTATION,
        chain_id=state.chain.chain_id,
        agent_registry=agent_registry,
        pubkey="0x" + pubkey.hex(),
        guardian=req.guardian,
        actor=req.actor or "0x0000000000000000000000000000000000000000",
        domain_id=req.domain_id or "0x" + ("00" * 32),
        uri=req.uri,
        deadline=req.deadline,
    )


@router.post("/v1/agent/{id}/onchain/sync", response_model=OnchainRecordDto)
async def onchain_sync_endpoint(
    id: str = Path(..., description="Agent DID"),
    state: AppState = Depends(get_state),
) -> OnchainRecordDto:
    fingerprint = onchain_registration.fingerprint_of_did(id)
    if not fingerprint:
        raise BadRequestError("did must be 'did:integrity:' followed by 64 lowercase hex")

    await check_onchain_rate_limit(state, "sync", id)
    registry = state.chain.agent_registry_address
    if not registry:
        raise ServiceUnavailableError("AgentRegistry is not in this Oracle's deployments file")

    block, rec = await state.chain.resolve_agent_record(fingerprint)
    if not rec or rec.get("registeredAt", 0) == 0:
        raise AgentNotFoundError(f"{id} is not registered on-chain")

    rec_pubkey = rec["pubkey"]
    if not onchain_registration.pubkey_matches_fingerprint(rec_pubkey, fingerprint):
        raise HTTPException(
            status_code=500,
            detail="AgentRegistry returned a record whose pubkey does not match DID",
        )

    row = await db.upsert_agent_onchain_record(
        state.pool,
        db.NewAgentOnchainRecord(
            agent_id=id,
            chain_id=state.chain.chain_id,
            registry_address=registry.lower(),
            pubkey=rec_pubkey,
            guardian=rec["guardian"],
            actor=rec.get("actor"),
            domain_id=rec.get("domainId", "0x" + ("00" * 32)),
            uri=rec.get("uri", ""),
            registered_at=rec["registeredAt"],
            retired_at=rec.get("retiredAt"),
            proof_kind=rec.get("proofKind", 1),
            synced_block=block,
        ),
    )

    return OnchainRecordDto(
        agent_id=row.agent_id,
        chain_id=row.chain_id,
        registry_address=row.registry_address,
        pubkey="0x" + row.pubkey.hex(),
        guardian=row.guardian,
        actor=row.actor,
        domain_id=row.domain_id,
        uri=row.uri,
        registered_at=row.registered_at,
        retired_at=row.retired_at,
        proof_kind=row.proof_kind,
        synced_block=row.synced_block,
        synced_at=row.synced_at,
        settlement_eligible=row.retired_at is None,
    )


@router.get("/v1/agent/{id}/handle")
async def get_agent_handle_endpoint(
    id: str = Path(..., description="Agent DID"),
    state: AppState = Depends(get_state),
) -> dict[str, Optional[str]]:
    handle = await db.get_xns_handle_for_agent(state.pool, id)
    return {"handle": handle}


@router.get("/v1/agent/{id}/vc")
async def get_agent_vc_endpoint(
    id: str = Path(..., description="Agent DID"),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    from integrity_oracle.handlers.ais import compute_ais_for_agent

    ais = await compute_ais_for_agent(state, id)
    row = await db.get_agent(state.pool, id)
    tier = row.verification_tier if row else 0
    return vc.issue_vc(id, int(round(ais.ais)), tier)


@router.get("/v1/agent/{id}/provenance")
async def get_provenance_endpoint(
    id: str = Path(..., description="Agent DID"),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    row = await db.get_agent(state.pool, id)
    if not row:
        raise AgentNotFoundError(id)
    return {
        "agent_id": id,
        "created_at": row.created_at.isoformat(),
        "verification_tier": row.verification_tier,
        "has_ed25519_key": row.ed25519_pubkey is not None,
        "has_eth_address": row.eth_address is not None,
    }


@router.get("/v1/agent/{id}/wallet")
async def get_agent_wallet_endpoint(
    id: str = Path(..., description="Agent DID"),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    row = await db.get_agent(state.pool, id)
    if not row:
        raise AgentNotFoundError(id)
    return {
        "agent_id": id,
        "eth_address": row.eth_address,
        "has_wallet": row.eth_address is not None,
    }


@router.get("/v1/agent/{id}/baas")
async def get_agent_baas_endpoint(
    id: str = Path(..., description="Agent DID"),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    row = await db.get_agent(state.pool, id)
    if not row:
        raise AgentNotFoundError(id)
    return {
        "agent_id": id,
        "status": "active",
        "baas_eligible": True,
        "verification_tier": row.verification_tier,
    }


@router.get("/v1/agent/{id}/erc8004")
async def get_erc8004_identity_endpoint(
    id: str = Path(..., description="Agent DID"),
    state: AppState = Depends(get_state),
) -> dict[str, Any] | None:
    row = await db.get_agent(state.pool, id)
    if not row:
        raise AgentNotFoundError(id)
    binding = await db.get_erc8004_binding(state.pool, id)
    if not binding:
        return None
    return {
        "agent_id": binding.agent_id,
        "chain_id": binding.chain_id,
        "identity_registry_address": binding.identity_registry_address,
        "agent_token_id": binding.agent_token_id,
        "registration_uri": binding.registration_uri,
        "registration_sha256": binding.registration_sha256,
        "nft_owner_address": binding.nft_owner_address,
        "agent_wallet_address": binding.agent_wallet_address,
        "binding_status": binding.binding_status,
        "verified_at": binding.verified_at.isoformat(),
        "last_checked_at": binding.last_checked_at.isoformat(),
    }


@router.post("/v1/agent/{id}/erc8004")
async def link_erc8004_identity_endpoint(
    req: LinkErc8004Request,
    id: str = Path(..., description="Agent DID"),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    row = await db.get_agent(state.pool, id)
    if not row:
        raise AgentNotFoundError(id)
    now = datetime.now(timezone.utc)
    binding_status = req.binding_status.strip().lower()
    if binding_status not in {"verified", "stale", "transfer_conflict"}:
        raise BadRequestError(
            "binding_status must be one of: verified, stale, transfer_conflict"
        )
    ontology_guard.validate_erc8004_binding(
        subject_did=id,
        binding={
            "chain_id": req.chain_id,
            "identity_registry_address": req.registry_address,
            "agent_token_id": str(req.token_id),
            "registration_uri": req.registration_uri or None,
            "registration_sha256": req.registration_sha256 or None,
            "nft_owner_address": req.nft_owner_address or None,
            "agent_wallet_address": req.agent_wallet_address or None,
            "binding_status": binding_status,
            "verified_at": now.isoformat() if binding_status == "verified" else None,
        },
    )
    if not req.registration_sha256 or not req.nft_owner_address:
        raise BadRequestError(
            "registration_sha256 and nft_owner_address are required to store an ERC-8004 binding"
        )
    binding = await db.upsert_erc8004_binding(
        state.pool,
        agent_id=id,
        chain_id=req.chain_id,
        identity_registry_address=req.registry_address,
        agent_token_id=str(req.token_id),
        registration_uri=req.registration_uri,
        registration_sha256=req.registration_sha256,
        nft_owner_address=req.nft_owner_address,
        agent_wallet_address=req.agent_wallet_address,
        binding_status=binding_status,
        verified_at=now,
    )
    return {
        "agent_id": binding.agent_id,
        "chain_id": binding.chain_id,
        "identity_registry_address": binding.identity_registry_address,
        "agent_token_id": binding.agent_token_id,
        "registration_uri": binding.registration_uri,
        "registration_sha256": binding.registration_sha256,
        "nft_owner_address": binding.nft_owner_address,
        "agent_wallet_address": binding.agent_wallet_address,
        "binding_status": binding.binding_status,
        "verified_at": binding.verified_at.isoformat(),
        "last_checked_at": binding.last_checked_at.isoformat(),
    }
