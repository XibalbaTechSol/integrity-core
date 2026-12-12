"""Tests for `integrity init` and the v2 registration envelope it produces.

The CLI is the only place a human touches identity, so these tests check the two
things a human cannot check by eye: that the private keys are NOT in the folder
they just created, and that the document written to disk actually verifies.
"""
from __future__ import annotations

import json
import stat

import pytest

from integrity_cli import subject_cmd
from integrity_sdk.identity import IdentityDocument, verify_registration
from integrity_sdk.identity.registration import build_registration_envelope, verify_registration as vr


def test_init_writes_a_public_document_and_keeps_keys_outside_the_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "keyhome"))
    root = tmp_path / "agent"
    root.mkdir()

    result = subject_cmd.init_subject(folder=str(root), name="demo")

    did_file = root / "agent.did.json"
    assert did_file.exists()
    payload = json.loads(did_file.read_text())
    assert payload["did_file_version"] == 2
    assert payload["subject"] == result["subject"]
    assert payload["document"]["doc_version"] == "integrity.identity.document.v2"
    assert {k["kid"] for k in payload["document"]["keys"]} == {
        "subject-1",
        "auth-1",
        "telemetry-1",
        "device-1",
    }
    assert payload["recoverable" if "recoverable" in payload else "guardian"] is None

    # The key store must not be inside the agent folder.
    store = subject_cmd._key_store(root)
    assert str(root.resolve()) not in str(store.resolve())
    for kid in ("subject-1", "auth-1", "telemetry-1", "device-1"):
        key_path = store / f"{kid}.pem"
        assert key_path.exists(), kid
        mode = stat.S_IMODE(key_path.stat().st_mode)
        assert mode == 0o600, f"{kid}.pem is mode {oct(mode)}, expected 0o600"

    # Nothing secret in the public file.
    text = did_file.read_text().lower()
    for marker in ("private", "pem", "secret", "seed"):
        assert marker not in text, f"agent.did.json leaks a {marker!r} field"


def test_init_records_that_an_unrecoverable_identity_is_unrecoverable(tmp_path, monkeypatch):
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "keyhome"))
    root = tmp_path / "agent"
    root.mkdir()
    result = subject_cmd.init_subject(folder=str(root))
    assert result["guardian"] is None
    assert result["recoverable"] is False


def test_init_refuses_to_overwrite_an_existing_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "keyhome"))
    root = tmp_path / "agent"
    root.mkdir()
    subject_cmd.init_subject(folder=str(root))
    with pytest.raises(Exception) as exc:
        subject_cmd.init_subject(folder=str(root))
    assert "refusing to overwrite" in str(exc.value)


def test_init_rejects_a_zero_memory_root(tmp_path, monkeypatch):
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "keyhome"))
    root = tmp_path / "agent"
    root.mkdir()
    with pytest.raises(Exception) as exc:
        subject_cmd.init_subject(folder=str(root), memory_root="0" * 64)
    assert "non-zero" in str(exc.value)


def test_init_rejects_a_malformed_guardian(tmp_path, monkeypatch):
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "keyhome"))
    root = tmp_path / "agent"
    root.mkdir()
    with pytest.raises(Exception) as exc:
        subject_cmd.init_subject(folder=str(root), guardian="someone@example.com")
    assert "did:integrity" in str(exc.value)


def test_the_document_on_disk_verifies_as_a_registration(tmp_path, monkeypatch):
    """The end-to-end property: what `init` wrote is what `register` can prove."""
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "keyhome"))
    root = tmp_path / "agent"
    root.mkdir()
    result = subject_cmd.init_subject(folder=str(root))

    payload = json.loads((root / "agent.did.json").read_text())
    document = IdentityDocument.from_dict(payload["document"])
    subject_key = subject_cmd._read_key(subject_cmd._key_store(root) / "subject-1.pem")

    envelope = build_registration_envelope(
        document,
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce="test-nonce",
        memory_root=result["memory_root"],
        guardian=payload.get("guardian"),
    )
    verified = verify_registration(envelope, require_nonce=False)
    assert verified.subject == result["subject"]
    assert verified.memory_root == result["memory_root"]
    assert verified.guardian is None


def test_has_v2_identity_is_false_for_an_empty_folder(tmp_path):
    assert subject_cmd.has_v2_identity(tmp_path) is False


def test_genesis_memory_root_is_non_zero_and_stable():
    root = subject_cmd.genesis_memory_root()
    assert len(root) == 64
    assert root != "0" * 64
    assert root == subject_cmd.genesis_memory_root()
