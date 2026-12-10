"""Unit tests for Phase 2 services:

- offchain_registration
- onchain_registration
- kyc
- verification
- reconciliation
- chain data structures
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from eth_account import Account

from integrity_oracle.chain import AgentRecord, PrimitiveSet
from integrity_oracle.kyc import (
    OPEN_SOURCE_ASSURANCE_PROFILE,
    IncompleteChecksError,
    InvalidSubjectReferenceError,
    InvalidValidityError,
    KycChecks,
    KycReceipt,
    NonceMismatchError,
    UnsupportedProfileError,
    receipt_message,
    verify_receipt,
)
from integrity_oracle.offchain_registration import (
    DID_PREFIX,
    DidKeyMismatchError,
    MalformedDidError,
    StaleError,
    signing_message,
    verify_proof,
)
from integrity_oracle.onchain_registration import (
    RegisterFields,
    attest,
    fingerprint_of_did,
    pubkey_matches_fingerprint,
    register_digest,
    settlement_eligible,
    verify_agent_signature,
)
from integrity_oracle.reconciliation import (
    ShieldObsRecord,
    WitnessSummary,
    compute_coverage_ratio_and_basis,
    evaluate_shield_witness,
    witness_query_since,
)
from integrity_oracle.verification import (
    TXT_PREFIX,
    InvalidDomainError,
    apply_dev_override,
    challenge_message,
    dev_tier_override,
    effective_tier,
    expected_txt_record,
    github_subject,
    parse_dev_overrides,
    revocation_message,
    validate_domain,
    validate_github_login,
    verify_revocation_signature,
)


# ─────────────────────────────────────────────────────────────────────────────
# Off-Chain Registration Tests
# ─────────────────────────────────────────────────────────────────────────────

def _make_agent(seed_byte: int = 7) -> tuple[Ed25519PrivateKey, str, str]:
    sk = Ed25519PrivateKey.from_private_bytes(bytes([seed_byte] * 32))
    pk = sk.public_key().public_bytes_raw()
    did = f"{DID_PREFIX}{hashlib.sha256(pk).hexdigest()}"
    return sk, did, pk.hex()


def test_offchain_registration_valid_proof():
    now = 1_800_000_000
    sk, did, pk_hex = _make_agent(7)
    msg = signing_message(did, pk_hex, now)
    sig_hex = sk.sign(msg).hex()

    recovered_pk = verify_proof(did, pk_hex, now, sig_hex, now)
    assert recovered_pk.hex() == pk_hex


def test_offchain_registration_accepts_0x_prefix():
    now = 1_800_000_000
    sk, did, pk_hex = _make_agent(7)
    msg = signing_message(did, pk_hex, now)
    sig_hex = "0x" + sk.sign(msg).hex().upper()

    recovered_pk = verify_proof(did, "0x" + pk_hex.upper(), now, sig_hex, now)
    assert recovered_pk.hex() == pk_hex


def test_offchain_registration_rejects_did_key_mismatch():
    now = 1_800_000_000
    sk, did, pk_hex = _make_agent(7)
    _, other_did, _ = _make_agent(8)
    msg = signing_message(other_did, pk_hex, now)
    sig_hex = sk.sign(msg).hex()

    with pytest.raises(DidKeyMismatchError):
        verify_proof(other_did, pk_hex, now, sig_hex, now)


def test_offchain_registration_rejects_stale_timestamp():
    now = 1_800_000_000
    sk, did, pk_hex = _make_agent(7)
    stale_ts = now - 400  # max skew is 300s
    msg = signing_message(did, pk_hex, stale_ts)
    sig_hex = sk.sign(msg).hex()

    with pytest.raises(StaleError):
        verify_proof(did, pk_hex, stale_ts, sig_hex, now)


# ─────────────────────────────────────────────────────────────────────────────
# On-Chain Registration & Attestation Tests
# ─────────────────────────────────────────────────────────────────────────────

def test_onchain_registration_attest_and_verify():
    sk, did, pk_hex = _make_agent(7)
    pk_bytes = bytes.fromhex(pk_hex)
    fp = fingerprint_of_did(did)
    assert fp is not None
    assert pubkey_matches_fingerprint(pk_bytes, fp)

    chain_id = 84532  # Base Sepolia
    registry = "0x1111111111111111111111111111111111111111"
    fields = RegisterFields(
        pubkey=pk_bytes,
        guardian="0x2222222222222222222222222222222222222222",
        actor="0x3333333333333333333333333333333333333333",
        domain_id=bytes(32),
        uri="https://example.com/agent.json",
        deadline=2_000_000_000,
    )

    digest = register_digest(chain_id, registry, fields)
    assert len(digest) == 32

    # Agent signs the digest with Ed25519
    agent_sig = sk.sign(digest).hex()
    verify_agent_signature(pk_bytes, digest, agent_sig)

    # Oracle attester signs with secp256k1
    attester = Account.create()
    attestation_sig = attest(attester.key, digest)
    assert len(attestation_sig) == 65

    # Check settlement eligibility
    assert settlement_eligible(None, "0x3333333333333333333333333333333333333333")
    assert not settlement_eligible(1_900_000_000, "0x3333333333333333333333333333333333333333")
    assert not settlement_eligible(None, None)


# ─────────────────────────────────────────────────────────────────────────────
# KYC Tests
# ─────────────────────────────────────────────────────────────────────────────

def test_kyc_valid_receipt_verification():
    provider_sk = Ed25519PrivateKey.generate()
    provider_pk = provider_sk.public_key().public_bytes_raw()

    now = datetime.now(timezone.utc)
    verified_at = now - timedelta(hours=1)
    expires_at = now + timedelta(days=90)
    agent_did = "did:integrity:1111111111111111111111111111111111111111111111111111111111111111"
    nonce = "challenge-nonce-xyz"

    checks = KycChecks(document_authenticity=True, biometric_liveness=True, sanctions_pep_screening=True)
    receipt = KycReceipt(
        provider="self_hosted_verifier",
        opaque_subject_reference="sub_abc12345",
        assurance_profile=OPEN_SOURCE_ASSURANCE_PROFILE,
        checks=checks,
        verified_at=verified_at,
        expires_at=expires_at,
        nonce=nonce,
        signature="",
    )

    msg = receipt_message(agent_did, receipt)
    sig_bytes = provider_sk.sign(msg.encode("utf-8"))
    receipt.signature = sig_bytes.hex()

    fp = verify_receipt(receipt, agent_did, nonce, provider_pk, now)
    assert len(fp) == 64


def test_kyc_rejects_incomplete_checks():
    provider_sk = Ed25519PrivateKey.generate()
    provider_pk = provider_sk.public_key().public_bytes_raw()
    now = datetime.now(timezone.utc)

    checks = KycChecks(document_authenticity=True, biometric_liveness=False, sanctions_pep_screening=True)
    receipt = KycReceipt(
        provider="test",
        opaque_subject_reference="sub_abc12345",
        assurance_profile=OPEN_SOURCE_ASSURANCE_PROFILE,
        checks=checks,
        verified_at=now,
        expires_at=now + timedelta(days=30),
        nonce="nonce",
        signature="",
    )
    with pytest.raises(IncompleteChecksError):
        verify_receipt(receipt, "did:integrity:123", "nonce", provider_pk, now)


def test_kyc_rejects_nonce_mismatch():
    provider_sk = Ed25519PrivateKey.generate()
    provider_pk = provider_sk.public_key().public_bytes_raw()
    now = datetime.now(timezone.utc)

    checks = KycChecks(document_authenticity=True, biometric_liveness=True, sanctions_pep_screening=True)
    receipt = KycReceipt(
        provider="test",
        opaque_subject_reference="sub_abc12345",
        assurance_profile=OPEN_SOURCE_ASSURANCE_PROFILE,
        checks=checks,
        verified_at=now,
        expires_at=now + timedelta(days=30),
        nonce="wrong-nonce",
        signature="",
    )
    with pytest.raises(NonceMismatchError):
        verify_receipt(receipt, "did:integrity:123", "expected-nonce", provider_pk, now)


# ─────────────────────────────────────────────────────────────────────────────
# Verification Ladder Tests
# ─────────────────────────────────────────────────────────────────────────────

def test_verification_challenge_and_revocation():
    sk, did, pk_hex = _make_agent(7)
    domain = "xibalba.solutions"
    nonce = "test-nonce-123"

    msg = challenge_message(did, domain, nonce)
    assert msg == f"integrity-domain-verification:v1:{did}:{domain}:{nonce}"

    txt = expected_txt_record("abcdef123456")
    assert txt == f"{TXT_PREFIX}abcdef123456"

    # Revocation
    rev_msg = revocation_message(did, 42, nonce, "domain transferred")
    rev_sig = sk.sign(rev_msg.encode("utf-8")).hex()
    verify_revocation_signature(bytes.fromhex(pk_hex), did, 42, nonce, "domain transferred", rev_sig)


def test_verification_domain_and_github_guards():
    validate_domain("agent.example.com")
    validate_domain("foo-bar.org")

    with pytest.raises(InvalidDomainError):
        validate_domain("no-dots")
    with pytest.raises(InvalidDomainError):
        validate_domain("-invalid-start.com")

    validate_github_login("octocat")
    validate_github_login("agent-dev-1")
    assert github_subject("OctoCat") == "github:octocat"

    with pytest.raises(InvalidDomainError):
        validate_github_login("-bad-start")
    with pytest.raises(InvalidDomainError):
        validate_github_login("bad--double-hyphen")


def test_verification_dev_tier_overrides(monkeypatch):
    assert effective_tier(1, [2]) == 2
    assert effective_tier(1, []) == 1

    monkeypatch.setenv("INTEGRITY_ENABLE_DEV_TIER_OVERRIDES", "1")
    monkeypatch.setenv("INTEGRITY_DEV_TIER_OVERRIDES", "agent1=3,agent2=2")

    assert dev_tier_override("agent1") == 3
    assert dev_tier_override("agent2") == 2
    assert dev_tier_override("agent3") is None

    tier, source = apply_dev_override("agent1", 1)
    assert tier == 3
    assert source == "dev_override"

    # Does not lower earned tier
    tier, source = apply_dev_override("agent2", 3)
    assert tier == 3
    assert source == "verified"


# ─────────────────────────────────────────────────────────────────────────────
# Reconciliation & Shield Witness Tests
# ─────────────────────────────────────────────────────────────────────────────

def test_shield_witness_evaluation():
    now = datetime.now(timezone.utc)
    records = [
        ShieldObsRecord(
            device_id="dev-1",
            sequence=1,
            executions_witnessed=10,
            executions_suppressed=1,
            window_end=now - timedelta(minutes=2),
            is_target=True,
        ),
        ShieldObsRecord(
            device_id="dev-1",
            sequence=2,
            executions_witnessed=15,
            executions_suppressed=0,
            window_end=now - timedelta(minutes=1),
            is_target=True,
        ),
    ]

    summary = evaluate_shield_witness(records, boundary_ok=True, now=now)
    assert summary.present is True
    assert summary.complete is True
    assert summary.witnessed == 25
    assert summary.suppressed == 1

    ratio, basis = compute_coverage_ratio_and_basis(20, 20, summary)
    assert ratio == 20.0 / 25.0
    assert basis == "shield_witness"


def test_shield_witness_gap_causes_incomplete():
    now = datetime.now(timezone.utc)
    # Gap between sequence 1 and sequence 3
    records = [
        ShieldObsRecord(
            device_id="dev-1",
            sequence=1,
            executions_witnessed=10,
            executions_suppressed=0,
            window_end=now - timedelta(minutes=2),
            is_target=True,
        ),
        ShieldObsRecord(
            device_id="dev-1",
            sequence=3,
            executions_witnessed=10,
            executions_suppressed=0,
            window_end=now - timedelta(minutes=1),
            is_target=True,
        ),
    ]

    summary = evaluate_shield_witness(records, boundary_ok=True, now=now)
    assert summary.present is True
    assert summary.complete is False  # gapped sequence!

    ratio, basis = compute_coverage_ratio_and_basis(10, 12, summary)
    assert ratio == 10.0 / 12.0
    assert basis == "self_reported"  # fallback to self-reported


def test_shield_witness_staleness():
    now = datetime.now(timezone.utc)
    # Witness older than 15 minutes (WITNESS_STALENESS_SECS = 900)
    records = [
        ShieldObsRecord(
            device_id="dev-1",
            sequence=1,
            executions_witnessed=10,
            executions_suppressed=0,
            window_end=now - timedelta(minutes=20),
            is_target=True,
        ),
    ]

    summary = evaluate_shield_witness(records, boundary_ok=True, now=now)
    assert summary.present is True
    assert summary.complete is False  # stale!
