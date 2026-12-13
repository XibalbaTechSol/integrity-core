"""XNS claim authentication: POST /v1/xns/claim requires a signed
`integrity.xns.claim.v1` proof (mirrors the Rust oracle's claim tests)."""

from __future__ import annotations

import hashlib
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from integrity_oracle.app import create_app
from integrity_oracle.config import PhiBackstopMode
from integrity_oracle.error import BadRequestError, ClaimProofRejectedError
from integrity_oracle.handlers import xns as xns_handlers
from integrity_oracle.handlers.xns import ClaimXnsHandleRequest, verify_xns_claim_request
from integrity_oracle.offchain_registration import (
    MAX_SKEW_SECS,
    XNS_CLAIM_DOMAIN,
    xns_claim_signing_message,
)
from integrity_oracle.ratelimit import RateLimiter
from integrity_oracle.state import AppState
from integrity_oracle.stream import EventBroadcaster

NOW = 1_800_000_000
# Same seed-7 golden key the Rust/SDK registration tests pin.
GOLDEN_PUBKEY_SEED7_HEX = "ea4a6c63e29c520abef5507b132ec5f9954776aebebe7b92421eea691446d22c"


def agent(seed: int):
    sk = Ed25519PrivateKey.from_private_bytes(bytes([seed] * 32))
    pub = sk.public_key().public_bytes_raw()
    did = "did:integrity:" + hashlib.sha256(pub).hexdigest()
    return sk, did, pub.hex()


def claim_body(seed=7, handle="atlas", ts=NOW, signer_seed=None):
    sk, did, pub_hex = agent(seed)
    signer = agent(signer_seed)[0] if signer_seed is not None else sk
    sig = signer.sign(xns_claim_signing_message(did, handle, pub_hex, ts)).hex()
    return {
        "agent_id": did,
        "handle": handle,
        "ed25519_pubkey_hex": pub_hex,
        "timestamp": ts,
        "signature": sig,
    }


def test_claim_signing_message_golden_vector():
    _, did, pub_hex = agent(7)
    assert pub_hex == GOLDEN_PUBKEY_SEED7_HEX
    assert XNS_CLAIM_DOMAIN == "integrity.xns.claim.v1"
    assert xns_claim_signing_message(did, "atlas", pub_hex, NOW).decode() == (
        '{"agent_id":"%s","domain":"integrity.xns.claim.v1",'
        '"ed25519_pubkey_hex":"%s","handle":"atlas","timestamp":1800000000}'
        % (did, GOLDEN_PUBKEY_SEED7_HEX)
    )


def test_valid_proof_accepted():
    verify_xns_claim_request(ClaimXnsHandleRequest(**claim_body()), NOW)


def test_missing_proof_rejected_401():
    _, did, _ = agent(7)
    req = ClaimXnsHandleRequest(agent_id=did, handle="atlas")
    with pytest.raises(ClaimProofRejectedError) as e:
        verify_xns_claim_request(req, NOW)
    assert e.value.status_code == 401
    # Partial proof is still unauthenticated.
    body = claim_body()
    del body["ed25519_pubkey_hex"]
    with pytest.raises(ClaimProofRejectedError):
        verify_xns_claim_request(ClaimXnsHandleRequest(**body), NOW)


def test_wrong_signer_rejected_401():
    req = ClaimXnsHandleRequest(**claim_body(signer_seed=9))
    with pytest.raises(ClaimProofRejectedError) as e:
        verify_xns_claim_request(req, NOW)
    assert e.value.status_code == 401


def test_stale_timestamp_rejected_401():
    req = ClaimXnsHandleRequest(**claim_body(ts=NOW - MAX_SKEW_SECS - 1))
    with pytest.raises(ClaimProofRejectedError) as e:
        verify_xns_claim_request(req, NOW)
    assert e.value.status_code == 401


def test_proof_for_different_handle_rejected_401():
    body = claim_body(handle="atlas")
    body["handle"] = "other"
    with pytest.raises(ClaimProofRejectedError) as e:
        verify_xns_claim_request(ClaimXnsHandleRequest(**body), NOW)
    assert e.value.status_code == 401


def test_malformed_pubkey_rejected_400():
    body = claim_body()
    body["ed25519_pubkey_hex"] = "abcd"
    with pytest.raises(BadRequestError) as e:
        verify_xns_claim_request(ClaimXnsHandleRequest(**body), NOW)
    assert e.value.status_code == 400


@pytest.fixture
def client_and_db(monkeypatch):
    pool = MagicMock()
    config = MagicMock()
    config.telemetry_rate_limit_per_minute = 100
    config.registration_rate_limit_per_minute = 60
    config.phi_backstop_mode = PhiBackstopMode.REJECT
    config.oracle_api_key = None
    config.chain_id = 8453
    state = AppState(
        pool=pool,
        rate_limiter=RateLimiter(),
        config=config,
        broadcaster=EventBroadcaster(),
    )
    db = MagicMock()
    db.get_xns_handle_for_agent = AsyncMock(return_value=None)
    db.xns_handle_available = AsyncMock(return_value=True)
    db.resolve_xns_handle = AsyncMock(return_value=None)
    db.claim_xns_handle = AsyncMock(return_value=None)
    monkeypatch.setattr(xns_handlers, "db", db)
    return TestClient(create_app(state)), db


def test_endpoint_rejects_unauthenticated_claim_before_db(client_and_db):
    client, db = client_and_db
    _, did, _ = agent(7)
    res = client.post("/v1/xns/claim", json={"agent_id": did, "handle": "atlas"})
    assert res.status_code == 401
    assert "xns claim proof rejected" in res.json()["error"]
    db.claim_xns_handle.assert_not_called()
    db.get_xns_handle_for_agent.assert_not_called()


def test_endpoint_accepts_valid_signed_claim(client_and_db):
    client, db = client_and_db
    body = claim_body(ts=int(time.time()))
    res = client.post("/v1/xns/claim", json=body)
    assert res.status_code == 200, res.text
    assert res.json() == {"agent_id": body["agent_id"], "handle": "atlas"}
    db.claim_xns_handle.assert_awaited_once()
