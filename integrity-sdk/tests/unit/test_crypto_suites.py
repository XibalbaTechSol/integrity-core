"""Tests for modular crypto-agility (`integrity_sdk.crypto.suites`, DID, packs, receipts, BCC).

Proves:
1. All registered suites (`ed25519`, `ed448`, `ml-dsa-44`, `ml-dsa-65`, `ml-dsa-87`,
   `hybrid-ed25519-ml-dsa-65`) generate keys, serialize/deserialize PEM, encode/decode
   multibase, sign, and verify deterministically.
2. Backward compatibility: `ed25519` DIDs (`sha256(raw_32B_pk)`), PKCS#8 PEMs, and
   `Ed25519VerificationKey2020` documents remain byte-for-byte unchanged.
3. Domain-separated non-Ed25519 DID fingerprints (`sha256(multicodec || raw_pk)`).
4. Hybrid `AND` composition + signature-stripping resistance:
   - Corrupting EITHER the Ed25519 half OR the ML-DSA-65 half fails verification.
   - Extracting the 64-byte Ed25519 prefix from a `hybrid-ed25519-ml-dsa-65` signature
     and replaying it against the same Ed25519 public key fails verification because
     hybrid signing binds `b"integrity.hybrid.ed25519-mldsa65.v1\\x00" || message`.
5. End-to-end policy pack (`sign_pack` / `load_pack`), receipt log (`ReceiptLog` /
   `verify_log` / `verify_inclusion`), signed HTTP body (`sign_body` / `verify_body`),
   and BCC commitment (`build_bcc_commitment` / `verify_bcc_commitment`) across
   `ed25519`, `ml-dsa-65`, and `hybrid-ed25519-ml-dsa-65`.
6. Algorithm-downgrade / substitution rejection: signing with Suite A while claiming
   trusted signer of Suite B fails closed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from integrity_sdk import bcc, did
from integrity_sdk.core.packs import PackError, load_pack, sign_pack
from integrity_sdk.core.receipts import ReceiptError, ReceiptLog, hmac_identifier, verify_inclusion, verify_log
from integrity_sdk.core.signed_body import sign_body, verify_body
from integrity_sdk.crypto.suites import (
    HYBRID_SUITE_ID,
    SUITE_REGISTRY,
    UnsupportedSuiteError,
    compute_did_fingerprint,
    decode_multibase_pubkey,
    encode_multibase_pubkey,
    get_suite,
    get_suite_by_alg_id,
    list_suites,
    verify_with_multibase,
)


ALL_SUITES = tuple(SUITE_REGISTRY.keys())


@pytest.mark.parametrize("suite_id", ALL_SUITES)
def test_suite_roundtrip_keygen_pem_multibase_sign_verify(suite_id: str):
    kp = did.Keypair.generate(suite=suite_id)
    assert kp.suite_id == suite_id
    suite = get_suite(suite_id)
    assert get_suite_by_alg_id(suite.alg_id).suite_id == suite_id
    assert len(kp.public_bytes()) == suite.public_key_bytes

    # PEM round-trip preserves exact public and raw private bytes
    pem = kp.private_pem()
    reloaded = did.Keypair.from_pem(pem)
    assert reloaded.suite_id == suite_id
    assert reloaded.public_bytes() == kp.public_bytes()
    assert reloaded.private_bytes_raw() == kp.private_bytes_raw()

    # Multibase self-describes exact suite and key bytes
    mb = kp.public_key_multibase()
    decoded_suite, decoded_pk = decode_multibase_pubkey(mb)
    assert decoded_suite.suite_id == suite_id
    assert decoded_pk == kp.public_bytes()

    # Sign & verify
    msg = b"integrity modular crypto-agility canonical payload"
    sig = kp.sign(msg)
    assert len(sig) == suite.signature_bytes
    assert verify_with_multibase(mb, msg, sig) is True
    assert did.verify_signature(kp.public_bytes(), msg, sig, suite=suite_id) is True

    # Tampered message or tampered signature fails closed
    assert verify_with_multibase(mb, msg + b"!", sig) is False
    flipped = bytearray(sig)
    flipped[len(flipped) // 2] ^= 0xFF
    assert verify_with_multibase(mb, msg, bytes(flipped)) is False


def test_ed25519_backward_compatibility_is_exact():
    kp = did.Keypair.generate()
    assert kp.suite_id == "ed25519"
    expected_fp = hashlib.sha256(kp.public_bytes()).hexdigest()
    assert kp.did_fingerprint() == expected_fp
    assert did.fingerprint_for_pubkey(kp.public_bytes()) == expected_fp
    doc = did.build_did_document(kp.public_bytes())
    assert doc["id"] == f"did:integrity:{expected_fp}"
    assert doc["verificationMethod"][0]["type"] == "Ed25519VerificationKey2020"


def test_non_ed25519_fingerprint_is_domain_separated_by_multicodec():
    kp = did.Keypair.generate(suite="ml-dsa-65")
    suite = get_suite("ml-dsa-65")
    expected_fp = hashlib.sha256(suite.multicodec_prefix + kp.public_bytes()).hexdigest()
    assert kp.did_fingerprint() == expected_fp
    assert compute_did_fingerprint(kp.public_bytes(), "ml-dsa-65") == expected_fp
    # Must differ from unprefixed sha256(raw_pk)
    assert expected_fp != hashlib.sha256(kp.public_bytes()).hexdigest()


def test_hybrid_requires_both_halves_and_resists_signature_stripping():
    kp = did.Keypair.generate(suite=HYBRID_SUITE_ID)
    mb = kp.public_key_multibase()
    msg = b"critical post-state invariant transition"
    sig = kp.sign(msg)
    assert len(sig) == 64 + 3309

    # 1. Corrupting ONLY the Ed25519 half (first 64 bytes) MUST fail even though ML-DSA-65 is valid
    bad_ed = bytearray(sig)
    bad_ed[0] ^= 0x01
    assert verify_with_multibase(mb, msg, bytes(bad_ed)) is False

    # 2. Corrupting ONLY the ML-DSA-65 half (remaining 3309 bytes) MUST fail even though Ed25519 is valid
    bad_pq = bytearray(sig)
    bad_pq[100] ^= 0x01
    assert verify_with_multibase(mb, msg, bytes(bad_pq)) is False

    # 3. Signature-stripping attack: extracting the 64-byte Ed25519 signature and verifying
    #    it against the embedded 32-byte Ed25519 public key as a standalone Ed25519 signature
    #    over `msg` MUST fail due to `HYBRID_TRANSCRIPT_DOMAIN` binding!
    ed_pk_raw = kp.public_bytes()[:32]
    stripped_ed_sig = sig[:64]
    ed_mb = encode_multibase_pubkey(ed_pk_raw, "ed25519")
    assert verify_with_multibase(ed_mb, msg, stripped_ed_sig) is False


def test_unsupported_suite_and_unregistered_rsa_key_fail_closed():
    with pytest.raises(UnsupportedSuiteError):
        get_suite("rsa-2048")

    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    from cryptography.hazmat.primitives import serialization

    rsa_pem = rsa_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    with pytest.raises(TypeError, match="Unsupported private key type"):
        did.Keypair.from_pem(rsa_pem)


@pytest.mark.parametrize("suite_id", ("ed25519", "ml-dsa-65", "hybrid-ed25519-ml-dsa-65"))
def test_did_store_and_did_file_across_suites(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suite_id: str):
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "did_store"))
    agent_name = f"agent-{suite_id}"
    agent_did, kp, doc = did.load_or_create_did(agent_name, suite=suite_id)
    assert kp.suite_id == suite_id
    assert doc["verificationMethod"][0]["type"] == get_suite(suite_id).verification_method_type

    # Reloads idempotently from disk without regenerating
    reloaded_did, reloaded_kp, reloaded_doc = did.load_or_create_did(agent_name)
    assert reloaded_did == agent_did
    assert reloaded_kp.suite_id == suite_id
    assert reloaded_kp.public_bytes() == kp.public_bytes()
    assert reloaded_doc["id"] == agent_did

    # Public harness `agent.did.json` round-trip
    profile_root = tmp_path / f"profile-{suite_id}"
    profile_root.mkdir()
    did.write_did_file(
        profile_root,
        did=agent_did,
        public_key=kp.public_bytes(),
        agent_id=agent_name,
        harness="agy",
        profile="default",
        suite=suite_id,
    )
    loaded_file = did.read_did_file(profile_root)
    assert loaded_file is not None
    assert loaded_file["did"] == agent_did
    assert loaded_file["public_key_multibase"] == kp.public_key_multibase()


@pytest.mark.parametrize("suite_id", ("ed25519", "ml-dsa-65", "hybrid-ed25519-ml-dsa-65"))
def test_packs_receipts_signed_body_and_bcc_across_suites(tmp_path: Path, suite_id: str):
    signer = did.Keypair.generate(suite=suite_id)
    other_suite = "ed25519" if suite_id != "ed25519" else "ml-dsa-65"
    untrusted_signer = did.Keypair.generate(suite=other_suite)

    # 1. Policy pack sign & load
    pack_dir = tmp_path / f"pack-{suite_id}"
    pack_dir.mkdir()
    (pack_dir / "pack.yaml").write_text(
        "pack_format: integrity.pack/1\n"
        "name: crypto-agile-pack\n"
        "version: 1.0.0\n"
        "kernel_range: '>=1.0.0'\n"
        "decision_contract: integrity.decision/1\n"
        "entrypoint: data.integrity.pack.decision\n"
        "event_classes:\n"
        "  tool.exec:\n"
        "    no_match: deny\n",
        encoding="utf-8",
    )
    (pack_dir / "policy.rego").write_text(
        "package integrity.pack\ndecision := {\"effect\": \"permit\", \"reason_code\": \"OK\"}\n",
        encoding="utf-8",
    )
    compiled = sign_pack(pack_dir, signer)
    loaded = load_pack(pack_dir, trusted_signers=[signer.public_key_multibase()])
    assert loaded.pack_hash == compiled.pack_hash
    assert loaded.signer_key == signer.public_key_multibase()

    # Cross-suite untrusted signer is refused
    with pytest.raises(PackError) as exc_info:
        load_pack(pack_dir, trusted_signers=[untrusted_signer.public_key_multibase()])
    assert exc_info.value.code == "UNTRUSTED_SIGNER"

    # 2. Chained Receipts + Merkle Checkpoint + Inclusion Proof
    hmac_key = b"\x42" * 32
    log = ReceiptLog(signer, log_id=f"gate-{suite_id}")
    r0 = log.append(
        agent_did=f"did:integrity:{signer.did_fingerprint()}",
        device_id_hmac=hmac_identifier(hmac_key, "device", "dev-1"),
        action_hmac=hmac_identifier(hmac_key, "action", "Bash"),
        event_class="tool.exec",
        pack_hash=compiled.pack_hash,
        decision="permit",
        reason_code="OK",
        mode="enforce",
    )
    cp = log.checkpoint()
    proof = log.inclusion_proof(0, cp)
    verify_log(log.receipts, trusted_signers=[signer.public_key_multibase()], checkpoint=cp)
    verify_inclusion(r0, proof, cp, trusted_signers=[signer.public_key_multibase()])

    with pytest.raises(ReceiptError) as r_exc:
        verify_log(log.receipts, trusted_signers=[untrusted_signer.public_key_multibase()], checkpoint=cp)
    assert r_exc.value.code == "UNTRUSTED_SIGNER"

    # 3. Signed HTTP Body
    signed = sign_body(signer, {"agent_id": f"did:integrity:{signer.did_fingerprint()}", "nonce": 1})
    assert verify_body(signer.public_key_multibase(), signed) is True
    assert verify_body(signer.public_bytes(), signed, suite=suite_id) is True
    assert verify_body(untrusted_signer.public_key_multibase(), signed) is False

    # 4. BCC Commitment
    commitment = bcc.build_bcc_commitment(
        agent_id=f"did:integrity:{signer.did_fingerprint()}",
        intent_type="payment",
        intent_payload={"to": "0x1111111111111111111111111111111111111111", "amount": 100},
        nonce=1,
        keypair=signer,
        chain_id=84532,
        verifying_contract="0x2222222222222222222222222222222222222222",
    )
    assert bcc.verify_bcc_commitment(commitment) is True
    assert bcc.verify_bcc_commitment(commitment, signer.public_bytes(), suite=suite_id) is True


def test_list_suites_exposes_classical_pqc_and_hybrid():
    suites = list_suites()
    assert len(suites) == 6
    assert any(s.spec.quantum_resistant and not s.spec.hybrid for s in suites)
    assert any(s.spec.quantum_resistant and s.spec.hybrid for s in suites)
