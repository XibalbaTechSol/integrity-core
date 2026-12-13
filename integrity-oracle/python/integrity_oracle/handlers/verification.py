"""FastAPI handlers for verification routes (DNS, GitHub, KYC, Revocation)."""

from __future__ import annotations

import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from integrity_oracle.crypto import verify_agent_signature
from integrity_oracle.db import (
    active_verification_tiers,
    consume_dns_challenge,
    effective_verification_tier,
    get_active_dns_challenge,
    get_agent,
    issue_dns_challenge,
    record_identity_verification,
)
from integrity_oracle.kyc import verify_receipt as kyc_verify
from integrity_oracle.state import AppState, get_state
from integrity_oracle.verification import (
    CHALLENGE_TTL_MINUTES,
    DNS_VERIFICATION_TTL_DAYS,
    TIER_DNS_VERIFIED,
    challenge_message,
    expected_txt_record,
    github_subject,
    resolve_verification_txt,
    validate_domain,
    validate_github_login,
    verify_txt_records,
)

router = APIRouter(tags=["verification"])


class DnsChallengeRequest(BaseModel):
    domain: str


class DnsChallengeResponse(BaseModel):
    message_to_sign: str
    txt_record_name: str
    txt_record_value_format: str
    domain: str
    nonce: str
    expires_at: str


class DnsVerifyRequest(BaseModel):
    domain: str


class VerificationResponse(BaseModel):
    agent_id: str
    method: str
    subject: str
    tier_granted: int
    effective_tier: int
    expires_at: str | None = None


class GithubChallengeRequest(BaseModel):
    github_login: str


class KycVerifyRequest(BaseModel):
    receipt_token: str


@router.post("/api/v1/agents/{did}/verifications/dns/challenge")
@router.post("/v1/agent/{did}/verification/dns/challenge")
@router.post("/v1/agent/{did}/verify/dns/challenge")
async def request_dns_challenge(
    did: str,
    req: DnsChallengeRequest,
    state: AppState = Depends(get_state),
) -> DnsChallengeResponse:
    agent = await get_agent(state.db_pool, did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})
    if not agent.ed25519_pubkey:
        raise HTTPException(status_code=400, detail={"error": "Agent has no Ed25519 key registered"})

    try:
        validate_domain(req.domain)
    except Exception as exc:
        raise HTTPException(status_code=400, detail={"error": f"Invalid domain: {exc}"})

    nonce = secrets.token_hex(16)
    from datetime import datetime, timedelta, timezone
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=CHALLENGE_TTL_MINUTES)
    challenge_id = await issue_dns_challenge(
        state.db_pool,
        agent_id=did,
        challenge_type="dns",
        subject=req.domain,
        nonce=nonce,
        expires_at=expires_at,
    )
    msg = challenge_message(did, req.domain, nonce)

    return DnsChallengeResponse(
        message_to_sign=msg,
        txt_record_name=f"_integrity.{req.domain}",
        txt_record_value_format=expected_txt_record("<hex-ed25519-signature>"),
        domain=req.domain,
        nonce=nonce,
        expires_at=expires_at.isoformat(),
    )


@router.post("/api/v1/agents/{did}/verifications/dns/verify")
@router.post("/v1/agent/{did}/verification/dns")
@router.post("/v1/agent/{did}/verify/dns")
async def verify_dns(
    did: str,
    req: DnsVerifyRequest,
    state: AppState = Depends(get_state),
) -> VerificationResponse:
    agent = await get_agent(state.db_pool, did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    challenge = await get_active_dns_challenge(state.db_pool, did, "dns", req.domain)
    if not challenge:
        raise HTTPException(status_code=400, detail={"error": "No active challenge found for domain"})

    # Resolve TXT records over DoH
    records = await resolve_verification_txt(req.domain)
    msg = challenge_message(did, req.domain, challenge["nonce"]).encode("utf-8")

    # Match signatures in TXT records
    matched_sig = None
    for r in records:
        if r.startswith("integrity-dns-v1="):
            sig_hex = r[len("integrity-dns-v1="):].strip()
            # Verify signature against agent's pubkey
            from integrity_oracle.crypto import AgentVerificationMethods, verify_agent_signature
            methods = AgentVerificationMethods(ed25519_pubkey_hex=agent.ed25519_pubkey)
            try:
                if verify_agent_signature(msg, sig_hex, methods):
                    matched_sig = sig_hex
                    break
            except Exception:
                pass

    if not matched_sig:
        raise HTTPException(status_code=400, detail={"error": "DNS verification signature check failed"})

    await consume_dns_challenge(state.db_pool, challenge["id"])
    rec = await record_identity_verification(
        state.db_pool,
        agent_id=did,
        verification_type="dns",
        subject=req.domain,
        tier=TIER_DNS_VERIFIED,
        evidence={"signature": matched_sig, "records": records},
        ttl_days=DNS_VERIFICATION_TTL_DAYS,
    )
    new_tier = await effective_verification_tier(state.db_pool, did)

    return VerificationResponse(
        agent_id=did,
        method="dns",
        subject=req.domain,
        tier_granted=TIER_DNS_VERIFIED,
        effective_tier=new_tier,
        expires_at=rec.expires_at.isoformat() if rec.expires_at else None,
    )


@router.post("/api/v1/agents/{did}/verifications/github/challenge")
@router.post("/v1/agent/{did}/verification/github/challenge")
@router.post("/v1/agent/{did}/verify/github/challenge")
async def request_github_challenge(
    did: str,
    req: GithubChallengeRequest,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    agent = await get_agent(state.db_pool, did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    validate_github_login(req.github_login)
    nonce = secrets.token_hex(16)
    subject = github_subject(req.github_login)
    from datetime import datetime, timedelta, timezone
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=CHALLENGE_TTL_MINUTES)
    challenge_id = await issue_dns_challenge(
        state.db_pool,
        agent_id=did,
        challenge_type="github",
        subject=subject,
        nonce=nonce,
        expires_at=expires_at,
    )
    msg = challenge_message(did, subject, nonce)
    return {
        "message_to_sign": msg,
        "github_login": req.github_login,
        "nonce": nonce,
        "expires_at": expires_at.isoformat(),
    }


@router.post("/api/v1/agents/{did}/verifications/kyc")
@router.post("/v1/agent/{did}/verification/kyc")
@router.post("/v1/agent/{did}/verify/kyc")
async def verify_kyc(
    did: str,
    req: KycVerifyRequest,
    state: AppState = Depends(get_state),
) -> VerificationResponse:
    agent = await get_agent(state.db_pool, did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    claims = kyc_verify(req.receipt_token)
    if not claims:
        raise HTTPException(status_code=400, detail={"error": "Invalid KYC receipt"})

    rec = await record_identity_verification(
        state.db_pool,
        agent_id=did,
        verification_type="kyc",
        subject=claims.subject if hasattr(claims, "subject") else "kyc_verified",
        tier=3,
        evidence={"claims": str(claims)},
        ttl_days=365,
    )
    new_tier = await effective_verification_tier(state.db_pool, did)

    return VerificationResponse(
        agent_id=did,
        method="kyc",
        subject="kyc_verified",
        tier_granted=3,
        effective_tier=new_tier,
        expires_at=rec.expires_at.isoformat() if rec.expires_at else None,
    )


@router.get("/api/v1/agents/{did}/verifications")
@router.get("/v1/agent/{did}/verifications")
@router.get("/v1/agent/{did}/verify")
async def get_verifications(
    did: str,
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    agent = await get_agent(state.db_pool, did)
    if not agent:
        raise HTTPException(status_code=404, detail={"error": "Agent not found"})

    tiers = await active_verification_tiers(state.db_pool, did)
    effective = await effective_verification_tier(state.db_pool, did)
    return {
        "agent_id": did,
        "active_tiers": tiers,
        "effective_tier": effective,
    }
