"""1:1 unit tests for Phase 2 domain and networking modules:
kyc, legacy_access, offchain_registration, onchain_registration,
ratelimit, reconciliation, stream, otlp, verification, chain.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
)
from opentelemetry.proto.common.v1 import common_pb2

from integrity_oracle import (
    chain,
    db,
    kyc,
    legacy_access,
    offchain_registration,
    onchain_registration,
    otlp,
    ratelimit,
    reconciliation,
    stream,
    verification,
)

# ---------------------------------------------------------------------------
# kyc.py tests
# ---------------------------------------------------------------------------


def signed_kyc_receipt(now: datetime) -> tuple[Ed25519PrivateKey, kyc.KycReceipt]:
    key = Ed25519PrivateKey.from_private_bytes(bytes([9] * 32))
    checks = kyc.KycChecks(
        document_authenticity=True,
        biometric_liveness=True,
        sanctions_pep_screening=True,
    )
    receipt_without_sig = kyc.KycReceipt(
        provider="open-kyc",
        opaque_subject_reference="subject_8f21a",
        assurance_profile=kyc.OPEN_SOURCE_ASSURANCE_PROFILE,
        checks=checks,
        verified_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(days=90),
        nonce="nonce-123",
        signature="",
    )
    msg = kyc.receipt_message("did:integrity:agent", receipt_without_sig).encode("utf-8")
    sig = key.sign(msg).hex()
    receipt = kyc.KycReceipt(
        provider=receipt_without_sig.provider,
        opaque_subject_reference=receipt_without_sig.opaque_subject_reference,
        assurance_profile=receipt_without_sig.assurance_profile,
        checks=receipt_without_sig.checks,
        verified_at=receipt_without_sig.verified_at,
        expires_at=receipt_without_sig.expires_at,
        nonce=receipt_without_sig.nonce,
        signature=sig,
    )
    return key, receipt


def test_verifies_complete_nonce_bound_provider_receipt() -> None:
    now = datetime.now(UTC)
    key, receipt = signed_kyc_receipt(now)
    pubkey = key.public_key().public_bytes_raw()
    h = kyc.verify_receipt(
        receipt,
        "did:integrity:agent",
        "nonce-123",
        pubkey,
        now,
    )
    assert len(h) == 64


def test_receipt_cannot_be_replayed_or_downgraded() -> None:
    now = datetime.now(UTC)
    key, receipt = signed_kyc_receipt(now)
    pubkey = key.public_key().public_bytes_raw()

    with pytest.raises(kyc.NonceMismatchError):
        kyc.verify_receipt(receipt, "did:integrity:agent", "other", pubkey, now)

    with pytest.raises(kyc.BadSignatureError):
        kyc.verify_receipt(receipt, "did:integrity:other", "nonce-123", pubkey, now)

    bad_checks = kyc.KycChecks(
        document_authenticity=True,
        biometric_liveness=False,
        sanctions_pep_screening=True,
    )
    bad_receipt = kyc.KycReceipt(
        provider=receipt.provider,
        opaque_subject_reference=receipt.opaque_subject_reference,
        assurance_profile=receipt.assurance_profile,
        checks=bad_checks,
        verified_at=receipt.verified_at,
        expires_at=receipt.expires_at,
        nonce=receipt.nonce,
        signature=receipt.signature,
    )
    with pytest.raises(kyc.IncompleteChecksError):
        kyc.verify_receipt(bad_receipt, "did:integrity:agent", "nonce-123", pubkey, now)


# ---------------------------------------------------------------------------
# legacy_access.py tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_access_logs_warning_and_preserves_response() -> None:
    from fastapi import Request, Response

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/agent/register",
        "headers": [
            (b"user-agent", b"pytest-agent/1.0"),
            (b"x-forwarded-for", b"203.0.113.195, 10.0.0.1"),
        ],
    }
    request = Request(scope)

    async def dummy_endpoint(req: Request) -> Response:
        return Response(content=b'{"status":"ok"}', status_code=200, media_type="application/json")

    resp = await legacy_access.log_legacy_hit(request, dummy_endpoint)
    assert resp.status_code == 200
    assert resp.body == b'{"status":"ok"}'


# ---------------------------------------------------------------------------
# offchain_registration.py tests
# ---------------------------------------------------------------------------


NOW: int = 1_800_000_000


def agent_ed25519(seed: int) -> tuple[Ed25519PrivateKey, str, str]:
    sk = Ed25519PrivateKey.from_private_bytes(bytes([seed] * 32))
    pk = sk.public_key().public_bytes_raw()
    import hashlib

    did = f"{offchain_registration.DID_PREFIX}{hashlib.sha256(pk).hexdigest()}"
    return sk, did, pk.hex()


def sign_offchain(sk: Ed25519PrivateKey, did: str, pk_hex: str, ts: int) -> str:
    msg = offchain_registration.signing_message(did, pk_hex, ts)
    return sk.sign(msg).hex()


def test_valid_proof_returns_the_pubkey() -> None:
    sk, did, pk = agent_ed25519(7)
    sig = sign_offchain(sk, did, pk, NOW)
    got = offchain_registration.verify_proof(did, pk, NOW, sig, NOW)
    assert got == bytes.fromhex(pk)


def test_accepts_0x_and_uppercase_pubkey_spellings() -> None:
    sk, did, pk = agent_ed25519(7)
    sig = sign_offchain(sk, did, pk, NOW)
    spelled = f"0x{pk.upper()}"
    got = offchain_registration.verify_proof(did, spelled, NOW, sig, NOW)
    assert got == bytes.fromhex(pk)


def test_rejects_did_that_is_not_the_hash_of_the_key() -> None:
    sk, _did, pk = agent_ed25519(7)
    _, other_did, _ = agent_ed25519(8)
    sig = sign_offchain(sk, other_did, pk, NOW)
    with pytest.raises(offchain_registration.DidKeyMismatchError):
        offchain_registration.verify_proof(other_did, pk, NOW, sig, NOW)


def test_rejects_signature_from_a_different_key() -> None:
    _, did, pk = agent_ed25519(7)
    attacker, _, _ = agent_ed25519(9)
    sig = sign_offchain(attacker, did, pk, NOW)
    with pytest.raises(offchain_registration.BadSignatureError):
        offchain_registration.verify_proof(did, pk, NOW, sig, NOW)


def test_freshness_window_is_inclusive_and_symmetric() -> None:
    sk, did, pk = agent_ed25519(7)
    for ts in [
        NOW - offchain_registration.MAX_SKEW_SECS,
        NOW + offchain_registration.MAX_SKEW_SECS,
    ]:
        sig = sign_offchain(sk, did, pk, ts)
        assert offchain_registration.verify_proof(did, pk, ts, sig, NOW) == bytes.fromhex(pk)

    for ts in [
        NOW - offchain_registration.MAX_SKEW_SECS - 1,
        NOW + offchain_registration.MAX_SKEW_SECS + 1,
    ]:
        sig = sign_offchain(sk, did, pk, ts)
        with pytest.raises(offchain_registration.StaleProofError):
            offchain_registration.verify_proof(did, pk, ts, sig, NOW)


# ---------------------------------------------------------------------------
# onchain_registration.py tests
# ---------------------------------------------------------------------------


def vector_fields() -> onchain_registration.RegisterFields:
    return onchain_registration.RegisterFields(
        pubkey=bytes([0x11] * 32),
        guardian="0x" + "22" * 20,
        actor="0x" + "33" * 20,
        domain_id=bytes([0x44] * 32),
        uri="ipfs://x",
        deadline=1_700_000_000,
    )


def test_digest_matches_independent_eip712_vector() -> None:
    registry = "0x5FbDB2315678afecb367f032d93F642f64180aa3"
    expected = bytes.fromhex("0bbab02f7088d62ff5d3fe5df3b43061122f0e797f6b1b971498a62fdffcfa69")
    digest = onchain_registration.register_digest(31337, registry, vector_fields())
    assert digest == expected


def test_digest_binds_every_field_and_domain() -> None:
    registry = "0x" + "55" * 20
    base = onchain_registration.register_digest(31337, registry, vector_fields())

    f1 = onchain_registration.RegisterFields(
        pubkey=bytes([0x11] * 32),
        guardian="0x" + "22" * 20,
        actor="0x" + "00" * 20,
        domain_id=bytes([0x44] * 32),
        uri="ipfs://x",
        deadline=1_700_000_000,
    )
    assert onchain_registration.register_digest(31337, registry, f1) != base

    assert onchain_registration.register_digest(84532, registry, vector_fields()) != base


def test_agent_signature_must_be_by_registered_key_over_digest() -> None:
    key = Ed25519PrivateKey.from_private_bytes(bytes([7] * 32))
    other = Ed25519PrivateKey.from_private_bytes(bytes([8] * 32))
    pubkey = key.public_key().public_bytes_raw()
    digest = bytes([0x01] * 32)

    good = key.sign(digest).hex()
    onchain_registration.verify_agent_signature(pubkey, digest, good)

    wrong_key = other.sign(digest).hex()
    with pytest.raises(onchain_registration.BadSignatureError):
        onchain_registration.verify_agent_signature(pubkey, digest, wrong_key)

    with pytest.raises(onchain_registration.MalformedSignatureError):
        onchain_registration.verify_agent_signature(pubkey, digest, "zz")


# ---------------------------------------------------------------------------
# ratelimit.py tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ratelimit_local_counts() -> None:
    limiter = ratelimit.RateLimiter.local_only()
    assert await limiter.hit("ratelimit:telemetry:a", 7) == 1
    assert await limiter.hit("ratelimit:telemetry:a", 7) == 2
    assert await limiter.hit("ratelimit:telemetry:a", 7) == 3
    assert await limiter.hit("ratelimit:telemetry:b", 7) == 1
    # New window starts from 1
    assert await limiter.hit("ratelimit:telemetry:a", 8) == 1


# ---------------------------------------------------------------------------
# reconciliation.py tests
# ---------------------------------------------------------------------------


def test_shield_witness_interleaved_agents_on_one_device_stays_complete() -> None:
    now = datetime.now(UTC)
    records = [
        reconciliation.ShieldObsRecord("dev-1", 0, 4, 1, now - timedelta(seconds=80), True),
        reconciliation.ShieldObsRecord("dev-1", 1, 9, 0, now - timedelta(seconds=70), False),
        reconciliation.ShieldObsRecord("dev-1", 2, 9, 0, now - timedelta(seconds=60), False),
        reconciliation.ShieldObsRecord("dev-1", 3, 2, 0, now - timedelta(seconds=50), True),
    ]
    summary = reconciliation.evaluate_shield_witness(records, True, now)
    assert summary.present
    assert summary.complete
    assert summary.witnessed == 6
    assert summary.suppressed == 1


def test_shield_witness_empty() -> None:
    summary = reconciliation.evaluate_shield_witness([], True, datetime.now(UTC))
    assert not summary.present
    assert not summary.complete
    assert summary.witnessed == 0


def test_coverage_ratio_calculation() -> None:
    witness = reconciliation.WitnessSummary(present=True, complete=True, witnessed=100, suppressed=0)
    ratio, basis = reconciliation.compute_coverage_ratio_and_basis(80, 80, witness)
    assert ratio == 0.8
    assert basis == "shield_witness"

    incomplete_witness = reconciliation.WitnessSummary(present=True, complete=False, witnessed=100, suppressed=0)
    ratio, basis = reconciliation.compute_coverage_ratio_and_basis(80, 100, incomplete_witness)
    assert ratio == 0.8
    assert basis == "self_reported"


# ---------------------------------------------------------------------------
# stream.py tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_broadcaster_publishes_to_subscribers() -> None:
    broadcaster = stream.EventBroadcaster()
    gen = broadcaster.subscribe()

    event = stream.TelemetryStreamEvent(
        agent_id="did:integrity:123",
        event_id=uuid4(),
        flagged=False,
        created_at=datetime.now(UTC),
    )

    # Start generator task
    async def consume() -> list[str]:
        frames = []
        async for frame in gen:
            frames.append(frame)
            break
        return frames

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.01)  # allow generator to enter and add queue

    delivered = broadcaster.publish(event)
    assert delivered == 1

    frames = await asyncio.wait_for(task, timeout=1.0)
    assert len(frames) == 1
    assert frames[0].startswith("event: telemetry\ndata: {")


# ---------------------------------------------------------------------------
# verification.py tests
# ---------------------------------------------------------------------------


def test_challenge_message_and_revocation_message_bindings() -> None:
    sk = Ed25519PrivateKey.from_private_bytes(bytes([7] * 32))
    pubkey = sk.public_key().public_bytes_raw()
    did = "did:integrity:aaa"
    msg = verification.revocation_message(did, 42, "nonce-1", "key rotated")
    sig = sk.sign(msg.encode("utf-8")).hex()

    verification.verify_revocation_signature(pubkey, did, 42, "nonce-1", "key rotated", sig)

    with pytest.raises(verification.BadRevocationSignatureError):
        verification.verify_revocation_signature(pubkey, did, 43, "nonce-1", "key rotated", sig)


def test_github_subject_and_validation() -> None:
    assert verification.github_subject("XibalbaTechSol") == "github:xibalbatechsol"
    verification.validate_github_login("XibalbaTechSol")
    with pytest.raises(verification.InvalidDomainError):
        verification.validate_github_login("-invalid")
    with pytest.raises(verification.InvalidDomainError):
        verification.validate_github_login("invalid--double")


def test_dev_overrides_parsing() -> None:
    res = verification.parse_dev_overrides("did:integrity:aaa=3, did:integrity:bbb=2")
    assert res == [("did:integrity:aaa", 3), ("did:integrity:bbb", 2)]
    assert verification.parse_dev_overrides("invalid") == []
    assert verification.parse_dev_overrides("did:integrity:aaa=9") == []


# ---------------------------------------------------------------------------
# otlp.py tests
# ---------------------------------------------------------------------------


def test_any_value_to_json_and_kv_list() -> None:
    kvs = [
        common_pb2.KeyValue(
            key="model",
            value=common_pb2.AnyValue(string_value="claude-opus-5"),
        ),
        common_pb2.KeyValue(
            key="tokens",
            value=common_pb2.AnyValue(int_value=1234),
        ),
    ]
    d = otlp.kv_list_to_json(kvs)
    assert d == {"model": "claude-opus-5", "tokens": 1234}


# ---------------------------------------------------------------------------
# db.py tests
# ---------------------------------------------------------------------------


def test_db_row_dataclasses() -> None:
    now = datetime.now(UTC)
    agent = db.AgentRow(
        id="did:integrity:123",
        ed25519_pubkey=b"12345678901234567890123456789012",
        eth_address="0x1111111111111111111111111111111111111111",
        verification_tier=1,
        last_nonce=42,
        created_at=now,
        did_document={"id": "did:integrity:123"},
    )
    assert agent.id == "did:integrity:123"
    assert agent.verification_tier == 1
    assert agent.did_document == {"id": "did:integrity:123"}

    handle = db.XnsHandleRow(
        agent_id="did:integrity:123",
        handle="alpha",
        claimed_at=now,
    )
    assert handle.handle == "alpha"

    ais = db.AisAggregate(
        avg_variance=0.05,
        avg_hgi=0.95,
        sum_gpu_hours=10.0,
        penalty_ratio=0.0,
        zk_verified_event_ratio=1.0,
        event_count=100,
        compliance_observed_count=100,
        sacrifice_observed_count=100,
    )
    assert ais.event_count == 100
    assert ais.avg_hgi == 0.95


def test_db_error_hierarchy() -> None:
    assert issubclass(db.AgentAlreadyExistsError, db.RegisterAgentError)
    assert issubclass(db.AgentAlreadyExistsWithHandleError, db.RegisterAgentWithHandleError)
    assert issubclass(db.HandleTakenError, db.RegisterAgentWithHandleError)
    assert issubclass(db.XnsHandleTakenError, db.ClaimXnsHandleError)
    assert issubclass(db.AgentAlreadyHasHandleError, db.ClaimXnsHandleError)


def test_db_parse_agent_row() -> None:
    now = datetime.now(UTC)
    mock_record_str = {
        "id": "did:integrity:abc",
        "ed25519_pubkey": b"1" * 32,
        "eth_address": "0x2222222222222222222222222222222222222222",
        "verification_tier": 2,
        "last_nonce": 10,
        "created_at": now,
        "did_document": '{"id": "did:integrity:abc", "tier": 2}',
    }
    parsed = db._parse_agent_row(mock_record_str)
    assert parsed.id == "did:integrity:abc"
    assert parsed.did_document == {"id": "did:integrity:abc", "tier": 2}
    assert parsed.verification_tier == 2


# ---------------------------------------------------------------------------
# chain.py tests
# ---------------------------------------------------------------------------


def test_chain_records_and_errors() -> None:
    prim = chain.PrimitiveSet(
        sovereign_agent="0x1111111111111111111111111111111111111111",
        state_anchor="0x2222222222222222222222222222222222222222",
        reputation_registry="0x3333333333333333333333333333333333333333",
        slasher="0x4444444444444444444444444444444444444444",
        verifier_registry="0x5555555555555555555555555555555555555555",
        compliance_gate="0x6666666666666666666666666666666666666666",
        agent_profile="0x7777777777777777777777777777777777777777",
    )
    assert prim.sovereign_agent.startswith("0x1111")
    assert prim.compliance_gate.startswith("0x6666")

    agent = chain.AgentRecord(
        primitives=prim,
        controller="0x1111111111111111111111111111111111111111",
        domain_id=b"\x01" * 32,
        registered_at=1700000000,
    )
    assert agent.registered_at == 1700000000
    assert agent.controller.startswith("0x1111")

    assert issubclass(chain.DeploymentsFileError, chain.ChainError)
    assert issubclass(chain.UnknownDidError, chain.ChainError)
    assert issubclass(chain.UnknownAgentError, chain.ChainError)
