"""Regression tests for Integrity identity v2 (subject / keys / envelopes).

Each test names the failure it prevents. A test that only proves the happy path
would not distinguish this design from the one it replaces, so every test here is
either a rejection case or a property the v1 scheme could not hold.
"""
from __future__ import annotations

import base64

import pytest

from integrity_sdk.core.jcs import sha256_hex
from integrity_sdk.identity import (
    EnvelopeNotYetValid,
    BodyHashMismatch,
    DocumentError,
    IdentityDocument,
    InMemoryNonceStore,
    KeyNotPermitted,
    KeyNotValidAtSigningTime,
    KeyPolicyError,
    KeyRecord,
    KeyRole,
    LifetimeExceeded,
    MalformedEnvelope,
    NonceReplayed,
    NonceStoreUnavailable,
    StaleEnvelope,
    UnknownKey,
    WrongAudience,
    canonical_handle,
    describe,
    handle_key,
    handles_equivalent,
    is_legacy_key_did,
    is_subject,
    new_key,
    new_subject,
    parse_subject,
    sign_envelope,
    verify_envelope,
)
from integrity_sdk.identity.handles import HandleError

AUD = "integrity:test-verifier"
T0 = 1_800_000_000


def _doc_with_roles():
    doc, subject_key = IdentityDocument.create(now=T0)
    store = InMemoryNonceStore()
    auth_record, auth_key = new_key(KeyRole.AUTHORIZE, kid="auth-1", now=T0)
    tele_record, tele_key = new_key(KeyRole.TELEMETRY, kid="tele-1", now=T0)
    update = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce="setup-1",
        add=[auth_record, tele_record],
        issued_at=T0,
    )
    doc = doc.apply_update(update, nonce_store=store, now=T0)
    return doc, subject_key, auth_key, tele_key, store


# ── subject identity ────────────────────────────────────────────────────────


def test_subject_is_random_and_roundtrips():
    a, b = new_subject(), new_subject()
    assert is_subject(a) and is_subject(b)
    assert a != b, "subject identifiers must be unlinkable, not derived from a counter"
    assert len(parse_subject(a)) == 16
    assert parse_subject(a) == parse_subject(a)


def test_legacy_key_derived_did_is_not_a_subject():
    legacy = "did:integrity:" + "a" * 64
    assert is_legacy_key_did(legacy)
    assert not is_subject(legacy)
    assert describe(legacy) == "legacy_key_did"
    assert describe("did:integrity:agent:" + "A" * 26) == "unknown", "base32 must be lowercase"


def test_document_refuses_to_be_rooted_on_a_legacy_key_did():
    with pytest.raises(Exception) as exc:
        IdentityDocument.create(subject="did:integrity:" + "b" * 64, now=T0)
    assert "legacy key-derived DID" in str(exc.value) or "subject identifier" in str(exc.value)


# ── key roles ───────────────────────────────────────────────────────────────


def test_telemetry_key_cannot_sign_an_authorization():
    _, _, _, tele_key, _ = _doc_with_roles()
    with pytest.raises(KeyNotPermitted):
        sign_envelope(
            typ="action.authorize",
            subject=new_subject(),
            kid="tele-1",
            role=KeyRole.TELEMETRY,
            keypair=tele_key,
            audience=AUD,
            nonce="n1",
            body={"action": "wire_funds"},
        )


def test_key_record_rejects_a_public_key_that_does_not_decode():
    with pytest.raises(KeyPolicyError):
        KeyRecord(kid="bad", role=KeyRole.AUTHORIZE, public_key_multibase="not-a-key")


def test_key_valid_at_is_interval_and_revocation_aware():
    record = KeyRecord(
        kid="k",
        role=KeyRole.AUTHORIZE,
        public_key_multibase=new_key(KeyRole.AUTHORIZE, kid="k", now=T0)[0].public_key_multibase,
        valid_from=T0,
        valid_until=T0 + 100,
        revoked_at=T0 + 50,
    )
    assert not record.valid_at(T0 - 1)
    assert record.valid_at(T0 + 10)
    assert not record.valid_at(T0 + 50), "revocation takes effect at revoked_at"
    assert not record.valid_at(T0 + 101)


# ── envelope verification ───────────────────────────────────────────────────


def test_verified_envelope_happy_path():
    doc, _, auth_key, _, store = _doc_with_roles()
    env = sign_envelope(
        typ="action.authorize",
        subject=doc.subject,
        kid="auth-1",
        role=KeyRole.AUTHORIZE,
        keypair=auth_key,
        audience=AUD,
        nonce="nonce-ok",
        body={"action": "read_ledger"},
        issued_at=T0,
    )
    verified = verify_envelope(
        env, keys=doc.key_set(), subject=doc.subject, audience=AUD, nonce_store=store, now=T0
    )
    assert verified.typ == "action.authorize"
    assert verified.role is KeyRole.AUTHORIZE
    assert verified.body == {"action": "read_ledger"}
    assert verified.body_hash == sha256_hex({"action": "read_ledger"})


def test_envelope_addressed_to_another_verifier_is_rejected():
    doc, _, auth_key, _, store = _doc_with_roles()
    env = sign_envelope(
        typ="action.authorize",
        subject=doc.subject,
        kid="auth-1",
        role=KeyRole.AUTHORIZE,
        keypair=auth_key,
        audience="integrity:some-other-service",
        nonce="n-aud",
        body={"action": "read_ledger"},
        issued_at=T0,
    )
    with pytest.raises(WrongAudience):
        verify_envelope(
            env, keys=doc.key_set(), subject=doc.subject, audience=AUD, nonce_store=store, now=T0
        )


def test_replayed_nonce_is_rejected():
    doc, _, auth_key, _, store = _doc_with_roles()
    env = sign_envelope(
        typ="action.authorize",
        subject=doc.subject,
        kid="auth-1",
        role=KeyRole.AUTHORIZE,
        keypair=auth_key,
        audience=AUD,
        nonce="nonce-once",
        body={"action": "read_ledger"},
        issued_at=T0,
    )
    verify_envelope(env, keys=doc.key_set(), subject=doc.subject, audience=AUD, nonce_store=store, now=T0)
    with pytest.raises(NonceReplayed):
        verify_envelope(
            env, keys=doc.key_set(), subject=doc.subject, audience=AUD, nonce_store=store, now=T0
        )


def test_tampered_body_is_rejected_even_with_a_valid_signature():
    doc, _, auth_key, _, store = _doc_with_roles()
    env = sign_envelope(
        typ="action.authorize",
        subject=doc.subject,
        kid="auth-1",
        role=KeyRole.AUTHORIZE,
        keypair=auth_key,
        audience=AUD,
        nonce="n-tamper",
        body={"action": "read_ledger"},
        issued_at=T0,
    )
    tampered = dict(env)
    tampered["body"] = {"action": "wire_funds"}
    with pytest.raises(BodyHashMismatch):
        verify_envelope(
            tampered, keys=doc.key_set(), subject=doc.subject, audience=AUD, nonce_store=store, now=T0
        )


def test_tampered_audience_breaks_the_signature():
    doc, _, auth_key, _, store = _doc_with_roles()
    env = sign_envelope(
        typ="action.authorize",
        subject=doc.subject,
        kid="auth-1",
        role=KeyRole.AUTHORIZE,
        keypair=auth_key,
        audience=AUD,
        nonce="n-aud2",
        body={"action": "read_ledger"},
        issued_at=T0,
    )
    tampered = dict(env)
    tampered["aud"] = "integrity:some-other-service"
    with pytest.raises(WrongAudience):
        verify_envelope(
            tampered, keys=doc.key_set(), subject=doc.subject, audience=AUD, nonce_store=store, now=T0
        )


def test_unknown_key_is_rejected():
    doc, subject_key, _, _, store = _doc_with_roles()
    env = sign_envelope(
        typ="identity.rotate",
        subject=doc.subject,
        kid="subject-9",
        role=KeyRole.SUBJECT,
        keypair=subject_key,
        audience=AUD,
        nonce="n-unknown",
        body={"prev_digest": doc.digest(), "add": [], "revoke": []},
        issued_at=T0,
    )
    with pytest.raises(UnknownKey):
        verify_envelope(
            env, keys=doc.key_set(), subject=doc.subject, audience=AUD, nonce_store=store, now=T0
        )


def test_expired_envelope_is_rejected():
    doc, _, auth_key, _, store = _doc_with_roles()
    env = sign_envelope(
        typ="action.authorize",
        subject=doc.subject,
        kid="auth-1",
        role=KeyRole.AUTHORIZE,
        keypair=auth_key,
        audience=AUD,
        nonce="n-exp",
        body={"action": "read_ledger"},
        issued_at=T0,
        lifetime_secs=60,
    )
    with pytest.raises(StaleEnvelope):
        verify_envelope(
            env, keys=doc.key_set(), subject=doc.subject, audience=AUD, nonce_store=store, now=T0 + 200
        )


def test_future_dated_envelope_is_rejected():
    doc, _, auth_key, _, store = _doc_with_roles()
    env = sign_envelope(
        typ="action.authorize",
        subject=doc.subject,
        kid="auth-1",
        role=KeyRole.AUTHORIZE,
        keypair=auth_key,
        audience=AUD,
        nonce="n-future",
        body={"action": "read_ledger"},
        issued_at=T0 + 600,
    )
    with pytest.raises(EnvelopeNotYetValid):
        verify_envelope(
            env, keys=doc.key_set(), subject=doc.subject, audience=AUD, nonce_store=store, now=T0
        )


def test_overlong_lifetime_is_rejected():
    doc, _, auth_key, _, store = _doc_with_roles()
    env = sign_envelope(
        typ="action.authorize",
        subject=doc.subject,
        kid="auth-1",
        role=KeyRole.AUTHORIZE,
        keypair=auth_key,
        audience=AUD,
        nonce="n-long",
        body={"action": "read_ledger"},
        issued_at=T0,
        lifetime_secs=86_400,
    )
    with pytest.raises(LifetimeExceeded):
        verify_envelope(
            env, keys=doc.key_set(), subject=doc.subject, audience=AUD, nonce_store=store, now=T0
        )


def test_missing_nonce_store_fails_closed():
    doc, _, auth_key, _, _ = _doc_with_roles()
    env = sign_envelope(
        typ="action.authorize",
        subject=doc.subject,
        kid="auth-1",
        role=KeyRole.AUTHORIZE,
        keypair=auth_key,
        audience=AUD,
        nonce="n-nostore",
        body={"action": "read_ledger"},
        issued_at=T0,
    )
    with pytest.raises(NonceStoreUnavailable):
        verify_envelope(env, keys=doc.key_set(), subject=doc.subject, audience=AUD, now=T0)


def test_unaddressed_envelope_cannot_be_built():
    _, _, auth_key, _, _ = _doc_with_roles()
    with pytest.raises(MalformedEnvelope):
        sign_envelope(
            typ="action.authorize",
            subject=new_subject(),
            kid="auth-1",
            role=KeyRole.AUTHORIZE,
            keypair=auth_key,
            audience="",
            nonce="n-noaud",
            body={},
        )


def test_body_hash_is_order_insensitive():
    """JCS canonicalisation means field order cannot change the signed digest."""
    assert sha256_hex({"b": 1, "a": 2}) == sha256_hex({"a": 2, "b": 1})


# ── rotation ────────────────────────────────────────────────────────────────


def test_rotation_adds_a_key_without_changing_the_subject():
    doc, subject_key, _, _, store = _doc_with_roles()
    before = doc.subject
    new_record, _ = new_key(KeyRole.AUTHORIZE, kid="auth-2", now=T0)
    update = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce="rotate-1",
        add=[new_record],
        issued_at=T0,
    )
    rotated = doc.apply_update(update, nonce_store=store, now=T0)
    assert rotated.subject == before, "rotation must not change the subject identifier"
    assert "auth-2" in rotated.keys
    assert rotated.version == doc.version + 1


def test_exact_envelope_replay_is_stopped_by_the_nonce():
    doc, subject_key, _, _, store = _doc_with_roles()
    update = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce="rotate-once",
        add=[new_key(KeyRole.AUTHORIZE, kid="auth-2", now=T0)[0]],
        issued_at=T0,
    )
    doc.apply_update(update, nonce_store=store, now=T0)
    with pytest.raises(NonceReplayed):
        doc.apply_update(update, nonce_store=store, now=T0)


def test_fresh_envelope_naming_an_old_digest_is_refused():
    """The splice attack: a new, validly signed update that still points at an older state."""
    doc, subject_key, _, _, store = _doc_with_roles()
    first_update = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce="rotate-a",
        add=[new_key(KeyRole.AUTHORIZE, kid="auth-2", now=T0)[0]],
        issued_at=T0,
    )
    first = doc.apply_update(first_update, nonce_store=store, now=T0)
    spliced = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce="rotate-b",
        add=[new_key(KeyRole.AUTHORIZE, kid="auth-3", now=T0)[0]],
        issued_at=T0,
    )
    with pytest.raises(DocumentError) as exc:
        first.apply_update(spliced, nonce_store=store, now=T0)
    assert "different document digest" in str(exc.value)


def test_rotation_cannot_revoke_the_last_subject_key():
    doc, subject_key, _, _, store = _doc_with_roles()
    update = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce="rotate-lock",
        revoke=["subject-1"],
        issued_at=T0,
    )
    with pytest.raises(DocumentError) as exc:
        doc.apply_update(update, nonce_store=store, now=T0)
    assert "no valid subject-role key" in str(exc.value)


def test_authorize_key_cannot_rewrite_the_key_set():
    doc, _, auth_key, _, store = _doc_with_roles()
    with pytest.raises(KeyNotPermitted):
        doc.build_update(
            subject_keypair=auth_key,
            subject_kid="auth-1",
            nonce="rotate-wrong",
            add=[],
        )


def test_revoked_key_cannot_sign_after_rotation():
    doc, subject_key, _, tele_key, store = _doc_with_roles()
    record, new_subject_key = new_key(KeyRole.SUBJECT, kid="subject-2", now=T0)
    update = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce="rotate-2",
        add=[record],
        revoke=["subject-1"],
        issued_at=T0,
    )
    rotated = doc.apply_update(update, nonce_store=store, now=T0)

    env = sign_envelope(
        typ="identity.rotate",
        subject=rotated.subject,
        kid="subject-1",
        role=KeyRole.SUBJECT,
        keypair=subject_key,
        audience=AUD,
        nonce="rotate-after",
        body={"prev_digest": rotated.digest(), "add": [], "revoke": []},
        issued_at=T0,
    )
    with pytest.raises(KeyNotValidAtSigningTime):
        verify_envelope(
            env,
            keys=rotated.key_set(),
            subject=rotated.subject,
            audience=AUD,
            nonce_store=store,
            now=T0,
        )

    # The replacement key is accepted.
    env2 = sign_envelope(
        typ="identity.rotate",
        subject=rotated.subject,
        kid="subject-2",
        role=KeyRole.SUBJECT,
        keypair=new_subject_key,
        audience=AUD,
        nonce="rotate-after-2",
        body={"prev_digest": rotated.digest(), "add": [], "revoke": []},
        issued_at=T0,
    )
    verify_envelope(
        env2, keys=rotated.key_set(), subject=rotated.subject, audience=AUD, nonce_store=store, now=T0
    )


def test_document_survives_json_roundtrip_and_keeps_its_digest():
    doc, _, _, _, _ = _doc_with_roles()
    restored = IdentityDocument.from_dict(doc.to_dict())
    assert restored.to_dict() == doc.to_dict()
    assert restored.digest() == doc.digest()


# ── handle canonicalisation ────────────────────────────────────────────────


def test_handle_canonicalisation_folds_case_and_strips_at():
    assert canonical_handle("Integrity.AGY") == "integrity.agy"
    assert canonical_handle("@Xibalba-Agent") == "xibalba-agent"
    assert handles_equivalent("AGY.integrity", "agy.Integrity")
    assert handle_key("AGY") == b"agy"


def test_handle_rejects_reserved_and_malformed_shapes():
    for bad in ("ab", "admin", "-lead", "trail-", "double..dot", "sp ace", "a" * 33):
        with pytest.raises(HandleError):
            canonical_handle(bad)


def test_handle_is_never_parseable_as_an_identifier():
    """A handle must not accidentally canonicalise into a subject or legacy DID."""
    assert not is_subject(canonical_handle("some-agent"))
    assert not is_legacy_key_did(canonical_handle("some-agent"))
