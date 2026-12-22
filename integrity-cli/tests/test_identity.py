"""Tests for integrity_cli.identity: Ed25519 keygen, DID document shape,
and the base58/multibase encoding used for publicKeyMultibase."""
from __future__ import annotations

import stat

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from integrity_cli import identity


def test_base58btc_encode_matches_known_vectors():
    # Standard "hello world" base58 test vector (used across base58
    # implementations, e.g. python-base58's own test suite).
    assert identity._base58btc_encode(b"hello world") == "StV1DL6CwTryKyV"
    # Leading zero bytes must become leading '1' characters.
    assert (
        identity._base58btc_encode(bytes([0x00, 0x00, 0x28, 0x7F, 0xB4, 0xCD]))
        == "11233QC4"
    )
    assert identity._base58btc_encode(b"") == ""


def test_generate_identity_creates_key_file_with_restricted_permissions():
    doc = identity.generate_identity("default")
    path = identity._key_path("default")
    assert path.parent == identity.agent_dir("default")
    assert path.exists()
    # Private key material must not be world/group readable.
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == stat.S_IRUSR | stat.S_IWUSR
    assert doc["id"].startswith("did:integrity:")


def test_generate_identity_refuses_overwrite_without_force():
    identity.generate_identity("default")
    with pytest.raises(FileExistsError):
        identity.generate_identity("default")
    # --force is required to overwrite.
    identity.generate_identity("default", force=True)


def test_did_document_matches_interface_contract_shape():
    doc = identity.generate_identity("default")
    assert set(doc.keys()) == {"id", "controller", "created", "verificationMethod"}
    assert doc["id"] == doc["controller"]
    assert doc["id"].startswith("did:integrity:")
    [vm] = doc["verificationMethod"]
    assert vm["id"] == f"{doc['id']}#key-1"
    assert vm["type"] == "Ed25519VerificationKey2020"
    assert vm["publicKeyMultibase"].startswith("z")


def test_harness_and_name_attribution_roundtrip_into_did_document():
    identity.generate_identity("default", harness="opencode", display_name="OpenCode")
    doc = identity.did_document("default")
    assert doc["harness"] == "opencode"
    assert doc["name"] == "OpenCode"
    # An explicit argument wins over the stored attribution, and reading with
    # an override never rewrites the stored document.
    assert identity.did_document("default", harness="codex")["harness"] == "codex"
    assert identity.did_document("default")["harness"] == "opencode"


def test_did_document_without_attribution_keeps_interface_contract_shape():
    identity.generate_identity("default")
    assert set(identity.did_document("default")) == {"id", "controller", "created", "verificationMethod"}


def test_load_private_key_roundtrips_with_generated_identity():
    doc = identity.generate_identity("default")
    loaded = identity.load_private_key("default")
    assert isinstance(loaded, Ed25519PrivateKey)
    # Loading the same identity's key must reproduce the same DID.
    assert identity.did_document_for_key(loaded.public_key())["id"] == doc["id"]


def test_load_private_key_missing_identity_raises_clear_error():
    with pytest.raises(FileNotFoundError, match="No identity named 'ghost'"):
        identity.load_private_key("ghost")


def test_slip10_ed25519_master_matches_the_spec_vector():
    seed = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    assert identity.derive_ed25519_seed(seed, "m").hex() == (
        "2b4be7f19ee27bbf30c667b642d5f4aa69fd169872f8fc3059c08ebae2eb19e7"
    )


def test_slip10_ed25519_child_matches_the_spec_vector():
    seed = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    assert identity.derive_ed25519_seed(seed, "m/0'").hex() == (
        "68e0fe46dfb67e368c75379acec591dad19df3cde26e63b93a8e704f1dade7a3"
    )


def test_slip10_ed25519_rejects_non_hardened_segments():
    with pytest.raises(ValueError):
        identity.derive_ed25519_seed(b"\x01" * 32, "m/0")


def test_different_identities_get_different_dids():
    doc_a = identity.generate_identity("a")
    doc_b = identity.generate_identity("b")
    assert doc_a["id"] != doc_b["id"]
