"""1:1 port of Rust unit tests for `crypto/{mod,ed25519,eip191,suites}.rs` and `merkle.rs`."""

from __future__ import annotations

import json
from pathlib import Path

import base58
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from integrity_oracle.crypto import (
    AgentVerificationMethods,
    NoVerificationMethodError,
    canonical_json_bytes,
    verify_agent_signature,
)
from integrity_oracle.crypto.ed25519 import (
    BadSignatureLengthError as Ed25519BadSigLen,
)
from integrity_oracle.crypto.ed25519 import (
    decode_multibase_ed25519_pubkey,
    verify_ed25519_signature,
)
from integrity_oracle.crypto.eip191 import (
    BadSignatureLengthError as Eip191BadSigLen,
)
from integrity_oracle.crypto.eip191 import (
    recover_eth_address,
    verify_eip191_signature,
)
from integrity_oracle.crypto.suites import (
    SuiteKind,
    compute_did_fingerprint,
    decode_multibase_pubkey,
    verify_raw,
    verify_stored_pubkey_hex,
)
from integrity_oracle.merkle import MerkleTree, hash_pair, keccak256, verify_proof

ORACLE_DIR = Path(__file__).resolve().parents[2]
MODULAR_VECTORS_PATH = (
    ORACLE_DIR / "backend" / "tests" / "fixtures" / "modular_crypto_vectors.json"
)


# ---------------------------------------------------------------------------
# JCS & crypto/mod.rs tests
# ---------------------------------------------------------------------------


def test_jcs_sorts_nested_object_keys() -> None:
    value = {"b": 1, "a": {"z": 1, "y": 2}, "c": [3, 2, 1]}
    assert canonical_json_bytes(value) == b'{"a":{"y":2,"z":1},"b":1,"c":[3,2,1]}'


def test_jcs_is_deterministic_regardless_of_input_key_order() -> None:
    assert canonical_json_bytes({"z": 1, "a": 2}) == canonical_json_bytes({"a": 2, "z": 1})


def test_jcs_passes_non_ascii_as_raw_utf8() -> None:
    assert canonical_json_bytes({"name": "café 日本語"}) == '{"name":"café 日本語"}'.encode()


def test_jcs_passes_astral_characters_as_raw_utf8() -> None:
    assert canonical_json_bytes({"emoji": "\U0001f389"}) == '{"emoji":"🎉"}'.encode()


def test_jcs_still_handles_quotes_and_backslashes_correctly() -> None:
    assert canonical_json_bytes({"text": 'say "hi"\\bye'}) == rb'{"text":"say \"hi\"\\bye"}'


def test_jcs_float_uses_ecmascript_number_to_string() -> None:
    assert canonical_json_bytes({"score": 0.1}) == b'{"score":0.1}'


def test_no_verification_method_is_a_distinct_error() -> None:
    methods = AgentVerificationMethods(ed25519_pubkey_hex=None, eth_address_hex=None)
    with pytest.raises(NoVerificationMethodError):
        verify_agent_signature(b"anything", "0xdead", methods)


# ---------------------------------------------------------------------------
# Ed25519 tests (crypto/ed25519.rs)
# ---------------------------------------------------------------------------

ED_MESSAGE = b"hello integrity oracle ed25519"
ED_PUBKEY_HEX = "7cc65a69212551a29579bc4787161dba269d2f43e8cdef931495192c4db72879"
ED_SIGNATURE_HEX = (
    "f4a42c385a80908b51666d94b1926e8382a5ff24046539a1116315d566885909"
    "c730255bf369bde134dc27a71967ec5ca738b2066c82e89bbe27a01ce476af03"
)


def test_ed25519_verifies_known_vector() -> None:
    assert verify_ed25519_signature(ED_MESSAGE, ED_SIGNATURE_HEX, ED_PUBKEY_HEX)


def test_ed25519_rejects_tampered_message() -> None:
    assert not verify_ed25519_signature(b"tampered", ED_SIGNATURE_HEX, ED_PUBKEY_HEX)


def test_ed25519_rejects_wrong_public_key() -> None:
    wrong_vk = Ed25519PrivateKey.from_private_bytes(bytes([7] * 32)).public_key()
    wrong_hex = wrong_vk.public_bytes_raw().hex()
    assert not verify_ed25519_signature(ED_MESSAGE, ED_SIGNATURE_HEX, wrong_hex)


def test_ed25519_malformed_signature_length_is_error() -> None:
    with pytest.raises(Ed25519BadSigLen):
        verify_ed25519_signature(ED_MESSAGE, "0xdead", ED_PUBKEY_HEX)


def test_ed25519_decodes_multibase_without_multicodec_prefix() -> None:
    pk_bytes = bytes.fromhex(ED_PUBKEY_HEX)
    encoded = "z" + base58.b58encode(pk_bytes).decode()
    assert decode_multibase_ed25519_pubkey(encoded).hex() == ED_PUBKEY_HEX


def test_ed25519_decodes_multibase_with_ed01_multicodec_prefix() -> None:
    pk_bytes = bytes.fromhex(ED_PUBKEY_HEX)
    encoded = "z" + base58.b58encode(b"\xed\x01" + pk_bytes).decode()
    assert decode_multibase_ed25519_pubkey(encoded).hex() == ED_PUBKEY_HEX


def test_ed25519_rejects_missing_z_prefix() -> None:
    with pytest.raises(ValueError):
        decode_multibase_ed25519_pubkey("abcdef")


# ---------------------------------------------------------------------------
# EIP-191 tests (crypto/eip191.rs)
# ---------------------------------------------------------------------------

EIP_MESSAGE = b"hello integrity oracle"
EIP_SIGNATURE = (
    "0x34a7bcdd9db950b8627a776dc689aff8620e4b749999004421ed2454779d48fa"
    "26448a700568bedcb82ffa65536e9b7cd8f748525a8e89777811638cd634f0821c"
)
EIP_ADDRESS = "0x5f9F8420Fc91E604e68c47C36DB92Cbd34B7C552"


def test_eip191_recovers_correct_address_for_cast_signature() -> None:
    recovered = recover_eth_address(EIP_MESSAGE, EIP_SIGNATURE)
    assert recovered == bytes.fromhex(EIP_ADDRESS[2:])


def test_eip191_verify_accepts_real_vector() -> None:
    assert verify_eip191_signature(EIP_MESSAGE, EIP_SIGNATURE, EIP_ADDRESS)


def test_eip191_verify_rejects_wrong_address() -> None:
    wrong_address = "0x000000000000000000000000000000000000dEaD"
    assert not verify_eip191_signature(EIP_MESSAGE, EIP_SIGNATURE, wrong_address)


def test_eip191_verify_rejects_tampered_message() -> None:
    assert not verify_eip191_signature(b"a different message", EIP_SIGNATURE, EIP_ADDRESS)


def test_eip191_malformed_signature_is_error() -> None:
    with pytest.raises(Eip191BadSigLen):
        verify_eip191_signature(EIP_MESSAGE, "0xdead", EIP_ADDRESS)


# ---------------------------------------------------------------------------
# Modular PQ & Hybrid suites (crypto/suites.rs)
# ---------------------------------------------------------------------------


def test_verifies_all_nist_pqc_and_hybrid_vectors() -> None:
    doc = json.loads(MODULAR_VECTORS_PATH.read_text())
    msg = doc["message_utf8"].encode("utf-8")
    for suite_name, entry in doc["suites"].items():
        expected_did = entry["did"]
        mb = entry["public_key_multibase"]
        sig_hex = entry["signature_hex"]

        suite, multicodec_bytes, raw_pk = decode_multibase_pubkey(mb)
        assert suite.suite_id() == suite_name

        fp = compute_did_fingerprint(suite, raw_pk)
        assert f"did:integrity:{fp}" == expected_did

        sig_bytes = bytes.fromhex(sig_hex)
        assert verify_raw(suite, raw_pk, msg, sig_bytes), f"failed for {suite_name}"

        stored_hex = raw_pk.hex() if suite == SuiteKind.ED25519 else multicodec_bytes.hex()
        assert verify_stored_pubkey_hex(msg, sig_hex, stored_hex)
        assert verify_agent_signature(
            msg, sig_hex, AgentVerificationMethods(ed25519_pubkey_hex=stored_hex)
        )

        assert not verify_raw(suite, raw_pk, b"tampered", sig_bytes)


def test_hybrid_rejects_corrupted_either_half_and_resists_stripping() -> None:
    doc = json.loads(MODULAR_VECTORS_PATH.read_text())
    msg = doc["message_utf8"].encode("utf-8")
    hyb = doc["suites"]["hybrid-ed25519-ml-dsa-65"]
    _, _, raw_pk = decode_multibase_pubkey(hyb["public_key_multibase"])
    sig_bytes = bytearray(bytes.fromhex(hyb["signature_hex"]))

    bad_ed = bytearray(sig_bytes)
    bad_ed[0] ^= 0x01
    assert not verify_raw(SuiteKind.HYBRID_ED25519_ML_DSA_65, raw_pk, msg, bytes(bad_ed))

    bad_pq = bytearray(sig_bytes)
    bad_pq[128] ^= 0x01
    assert not verify_raw(SuiteKind.HYBRID_ED25519_ML_DSA_65, raw_pk, msg, bytes(bad_pq))

    # Signature-stripping attack: first 64B replayed as standalone Ed25519 must fail
    assert not verify_raw(SuiteKind.ED25519, raw_pk[:32], msg, bytes(sig_bytes[:64]))


# ---------------------------------------------------------------------------
# Merkle tree tests (merkle.rs)
# ---------------------------------------------------------------------------


def test_keccak256_matches_known_empty_input_constant() -> None:
    expected = bytes.fromhex("c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470")
    assert keccak256(b"") == expected


def test_hash_pair_matches_independently_computed_cast_keccak_vector() -> None:
    leaf_a = bytes.fromhex("3ac225168df54212a25c1c01fd35bebfea408fdac2e31ddd6f80a4bbf9a5f1cb")
    leaf_b = bytes.fromhex("b5553de315e0edf504d9150af82dafa5c4667fa618ed0a6f19c69b41166c5510")
    expected = bytes.fromhex("805b21d846b189efaeb0377d6bb0d201b3872a363e607c25088f025b0c6ae1f8")
    assert hash_pair(leaf_a, leaf_b) == expected
    assert hash_pair(leaf_b, leaf_a) == expected


def test_single_leaf_tree_root_is_the_leaf_itself() -> None:
    leaf = keccak256(b"only-leaf")
    tree = MerkleTree([leaf])
    assert tree.root() == leaf
    assert tree.get_proof(0) == []


def test_every_leaf_in_a_larger_tree_produces_a_valid_proof() -> None:
    leaves = [keccak256(bytes([i])) for i in range(7)]
    tree = MerkleTree(leaves)
    root = tree.root()
    for i, leaf in enumerate(leaves):
        proof = tree.get_proof(i)
        assert proof is not None
        assert verify_proof(leaf, proof, root)


def test_tampered_leaf_fails_verification() -> None:
    leaves = [keccak256(bytes([i])) for i in range(4)]
    tree = MerkleTree(leaves)
    proof = tree.get_proof(2)
    assert proof is not None
    assert not verify_proof(keccak256(b"not-the-real-leaf"), proof, tree.root())


def test_odd_leaf_count_duplicates_last_node() -> None:
    leaves = [keccak256(bytes([i])) for i in range(3)]
    tree = MerkleTree(leaves)
    expected_root = hash_pair(hash_pair(leaves[0], leaves[1]), hash_pair(leaves[2], leaves[2]))
    assert tree.root() == expected_root
