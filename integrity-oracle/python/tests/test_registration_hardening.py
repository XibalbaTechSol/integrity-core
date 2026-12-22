"""Registration hardening parity tests (mirror Rust handlers.rs gate tests).

Bare off-chain registration is 403 by default; a valid DID document, a valid
handle, or the invite token satisfies the gate; per-IP rate limiting is
independent per source.
"""

from __future__ import annotations

import asyncio
import hashlib
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from integrity_oracle.config import invite_token_digest, parse_bool_env
from integrity_oracle.error import RateLimitedError, RegistrationForbiddenError
from integrity_oracle.offchain_registration import (
    OffchainRegisterRequest,
    invite_token_matches,
    precheck_offchain_registration,
    signing_message,
    valid_identity_document,
)
from integrity_oracle.ratelimit import RateLimiter

NOW = 1_800_000_000


def make_req(*, did_document="auto", handle=None) -> OffchainRegisterRequest:
    sk = Ed25519PrivateKey.from_private_bytes(bytes([7] * 32))
    raw_pub = sk.public_key().public_bytes_raw()
    did = "did:integrity:" + hashlib.sha256(raw_pub).hexdigest()
    sig = sk.sign(signing_message(did, raw_pub.hex(), NOW)).hex()
    if did_document == "auto":
        did_document = {
            "id": did,
            "controller": did,
            "verificationMethod": [
                {"id": did + "#key-1", "type": "Ed25519VerificationKey2020"}
            ],
        }
    return OffchainRegisterRequest(
        did=did,
        ed25519_pubkey_hex=raw_pub.hex(),
        timestamp=NOW,
        signature=sig,
        did_document=did_document,
        handle=handle,
    )


def run(req, limiter=None, **kwargs):
    return asyncio.run(
        precheck_offchain_registration(
            limiter or RateLimiter.local_only(), 30, req, NOW, **kwargs
        )
    )


def test_valid_identity_document_accepted():
    assert run(make_req())


def test_bare_registration_is_forbidden_by_default():
    with pytest.raises(RegistrationForbiddenError) as ei:
        run(make_req(did_document=None))
    assert ei.value.status_code == 403


def test_wrong_id_or_empty_verification_method_is_forbidden():
    req = make_req()
    req.did_document = {
        "id": "did:integrity:" + "0" * 64,
        "verificationMethod": [{"id": "x#key-1", "type": "Ed25519VerificationKey2020"}],
    }
    assert not valid_identity_document(req.did_document, req.did)
    with pytest.raises(RegistrationForbiddenError):
        run(req)

    req2 = make_req()
    req2.did_document = {"id": req2.did, "verificationMethod": []}
    with pytest.raises(RegistrationForbiddenError):
        run(req2)


def test_valid_handle_satisfies_gate_without_document():
    assert run(make_req(did_document=None, handle="atlas"))


def test_invite_token_satisfies_gate_and_wrong_token_does_not():
    digest = invite_token_digest("invite-123")
    assert run(
        make_req(did_document=None),
        invite_token="invite-123",
        invite_token_sha256=digest,
    )
    with pytest.raises(RegistrationForbiddenError):
        run(
            make_req(did_document=None),
            invite_token="invite-124",
            invite_token_sha256=digest,
        )
    # No invite configured: presenting one never satisfies the gate.
    with pytest.raises(RegistrationForbiddenError):
        run(make_req(did_document=None), invite_token="invite-123")
    assert invite_token_matches("invite-123", digest)
    assert not invite_token_matches(None, digest)
    assert not invite_token_matches("invite-123", None)


def test_require_identity_doc_false_restores_bare_registration():
    assert run(make_req(did_document=None), require_identity_doc=False)


def test_per_ip_rate_limit_is_independent():
    limiter = RateLimiter.local_only()
    req = make_req()
    assert run(req, limiter, client_ip="203.0.113.7", per_ip_limit_per_minute=1)
    with pytest.raises(RateLimitedError):
        run(req, limiter, client_ip="203.0.113.7", per_ip_limit_per_minute=1)
    assert run(req, limiter, client_ip="203.0.113.8", per_ip_limit_per_minute=1)


def test_config_parsing_defaults_and_digest():
    assert parse_bool_env("ORACLE_REQUIRE_IDENTITY_DOC", None, True) is True
    assert parse_bool_env("ORACLE_REQUIRE_IDENTITY_DOC", "false", True) is False
    assert parse_bool_env("ORACLE_REQUIRE_IDENTITY_DOC", "0", True) is False
    with pytest.raises(ValueError):
        parse_bool_env("ORACLE_REQUIRE_IDENTITY_DOC", "maybe", True)
    assert invite_token_digest(None) is None
    assert invite_token_digest("  ") is None
    digest = invite_token_digest("s3cret-invite")
    assert len(digest) == 64 and "s3cret" not in digest
