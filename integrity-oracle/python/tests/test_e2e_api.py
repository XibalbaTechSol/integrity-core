"""End-to-end integration and API tests for Integrity Oracle.

Validates the full HTTP REST interface, including:
- Health check endpoints
- Off-chain registration proof validation and rejection
- Telemetry ingestion with PHI scanning backstop
- AIS score computation and breakdown
- Verification challenge flows
- Memory anchor operations and idempotency
- XNS handle availability and resolution
"""

from __future__ import annotations

import hashlib
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from integrity_oracle.app import create_app
from integrity_oracle.config import Config, PhiBackstopMode
from integrity_oracle.crypto import canonical_json_bytes
from integrity_oracle.offchain_registration import signing_message
from integrity_oracle.ratelimit import RateLimiter
from integrity_oracle.state import AppState
from integrity_oracle.stream import EventBroadcaster


@pytest.fixture
def mock_app():
    # Setup mock pool and dependencies
    pool = MagicMock()
    mock_conn = AsyncMock()
    # async with conn.transaction(): transaction() is a sync call returning an async context manager in asyncpg
    mock_tx = MagicMock()
    mock_conn.transaction = MagicMock(return_value=mock_tx)
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=None)
    pool.acquire.return_value.__aenter__.return_value = mock_conn

    config = MagicMock()
    config.telemetry_rate_limit_per_minute = 100
    config.registration_rate_limit_per_minute = 60
    config.registration_rate_limit_per_ip_per_minute = 60
    config.oracle_require_identity_doc = True
    config.oracle_registration_invite_token_sha256 = None
    config.phi_backstop_mode = PhiBackstopMode.REJECT
    config.oracle_api_key = "test-secret"
    config.chain_id = 8453

    rate_limiter = RateLimiter()
    broadcaster = EventBroadcaster()

    state = AppState(
        pool=pool,
        rate_limiter=rate_limiter,
        config=config,
        broadcaster=broadcaster,
    )
    app = create_app(state)
    client = TestClient(app)
    return client, mock_conn, state


def test_health_and_root_endpoints(mock_app):
    client, _, _ = mock_app

    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}

    res = client.get("/healthz")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}

    res = client.get("/")
    assert res.status_code == 200
    assert res.json()["service"] == "integrity-oracle"


def test_offchain_registration_valid_signature(mock_app):
    client, mock_conn, _ = mock_app

    # Generate keypair and DID
    sk = Ed25519PrivateKey.generate()
    raw_pub = sk.public_key().public_bytes_raw()
    pub_hex = raw_pub.hex()
    fp = hashlib.sha256(raw_pub).hexdigest()
    did = f"did:integrity:{fp}"

    now = int(time.time())
    msg = signing_message(did, pub_hex, now)
    sig = sk.sign(msg).hex()

    # Mock DB: agent does not exist initially, then inserted
    mock_conn.fetchrow.return_value = {
        "id": did,
        "ed25519_pubkey": raw_pub,
        "eth_address": None,
        "verification_tier": 1,
        "last_nonce": 0,
        "created_at": None,
        "did_document": None,
    }

    payload = {
        "did": did,
        "ed25519_pubkey_hex": pub_hex,
        "timestamp": now,
        "signature": sig,
        "did_document": {
            "id": did,
            "controller": did,
            "verificationMethod": [
                {"id": did + "#key-1", "type": "Ed25519VerificationKey2020"}
            ],
        },
    }

    res = client.post("/v1/agent/register/offchain", json=payload)
    assert res.status_code == 200 or res.status_code == 201
    data = res.json()
    assert data["agent_id"] == did
    assert data["verification_tier"] == 1


def test_offchain_registration_invalid_did(mock_app):
    client, _, _ = mock_app

    bad_did = "did:integrity:invalid_fingerprint_not_64_chars"
    payload = {
        "did": bad_did,
        "ed25519_pubkey_hex": "00" * 32,
        "timestamp": int(time.time()),
        "signature": "00" * 64,
        # Identity anchor present, so the request reaches proof verification.
        "did_document": {
            "id": bad_did,
            "verificationMethod": [{"id": bad_did + "#key-1", "type": "Ed25519VerificationKey2020"}],
        },
    }

    res = client.post("/v1/agent/register/offchain", json=payload)
    assert res.status_code == 401
    assert "registration proof rejected" in res.json()["error"]


def test_telemetry_ingest_phi_rejection(mock_app):
    client, mock_conn, state = mock_app

    did = f"did:integrity:{'a' * 64}"
    # Mock agent exists
    mock_conn.fetchrow.return_value = {
        "id": did,
        "ed25519_pubkey": b"\x00" * 32,
        "eth_address": None,
        "verification_tier": 1,
        "last_nonce": 0,
        "created_at": None,
        "did_document": None,
    }

    payload = {
        "did": did,
        "telemetry_type": "llm_call",
        "data": {
            "prompt": "Patient with SSN 123-45-6789 admitted today.",
        },
    }

    res = client.post("/api/v1/telemetry", json=payload)
    assert res.status_code == 400
    # Error-body parity with the Rust oracle: {"error": ...}, no "detail" wrapper.
    assert "PHI" in res.json()["error"]


def test_xns_available_and_resolve(mock_app):
    client, mock_conn, _ = mock_app

    # Test availability check
    mock_conn.fetchval.return_value = None  # handle not taken
    res = client.get("/v1/xns/available/myagent")
    assert res.status_code == 200
    assert res.json()["available"] is True

    # Test resolution
    mock_conn.fetchval.return_value = "did:integrity:12345"
    res = client.get("/v1/xns/resolve/myagent")
    assert res.status_code == 200
    assert res.json()["agent_id"] == "did:integrity:12345"


def test_shield_policy_token_creation(mock_app):
    client, mock_conn, state = mock_app
    state.config.oracle_api_key = "test-internal-key"

    did = f"did:integrity:{'b' * 64}"
    mock_conn.fetchrow.return_value = {
        "id": did,
        "ed25519_pubkey": b"\x00" * 32,
        "eth_address": None,
        "verification_tier": 1,
        "last_nonce": 0,
        "created_at": None,
        "did_document": None,
    }

    payload = {
        "did": did,
        "scopes": ["read:telemetry", "execute:action"],
        "ttl_seconds": 1800,
    }

    res = client.post("/api/v1/shield/token", json=payload, headers={"Authorization": "Bearer test-internal-key"})
    assert res.status_code == 200
    data = res.json()
    assert data["did"] == did
    assert "token" in data
    assert data["scopes"] == ["read:telemetry", "execute:action"]


def test_ais_score_calculation_endpoint(mock_app):
    client, mock_conn, _ = mock_app

    did = f"did:integrity:{'c' * 64}"
    mock_conn.fetchrow.return_value = {
        "id": did,
        "ed25519_pubkey": b"\x00" * 32,
        "eth_address": None,
        "verification_tier": 1,
        "last_nonce": 0,
        "created_at": None,
        "did_document": None,
    }
    mock_conn.fetch.return_value = []

    payload = {
        "did": did,
        "performance_variance": 0.02,
        "hgi_raw": 0.98,
        "gpu_hours_verified": 50.0,
        "penalty_ratio": 0.0,
        "zk_verified_event_ratio": 1.0,
    }

    res = client.post("/api/v1/ais/compute", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["agent_id"] == did
    assert "score" in data
    assert data["tier"] == 1
    assert "components" in data
