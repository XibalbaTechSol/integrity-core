"""Route tests for identity v2 subject registration and resolution.

Each test names the failure it prevents. The registration path is permissionless, so
the only things standing between the Oracle and a forged identity are: the signature,
the audience, the nonce, and the memory-root gate. All four are tested here.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from integrity_oracle.app import create_app
from integrity_oracle.ratelimit import RateLimiter
from integrity_oracle.state import AppState
from integrity_oracle.stream import EventBroadcaster
from integrity_oracle.subjects import InMemorySubjectStore
from integrity_sdk.identity import (
    IdentityDocument,
    KeyRole,
    build_registration_envelope,
    new_key,
)
from integrity_sdk.identity.document import DEFAULT_AUDIENCE
from integrity_sdk.identity.registration import REGISTER_AUDIENCE

MEMORY_ROOT = "ab" * 32


@pytest.fixture
def client_and_store():
    config = MagicMock()
    config.registration_rate_limit_per_minute = 60
    state = AppState(
        pool=MagicMock(),
        rate_limiter=RateLimiter(),
        config=config,
        broadcaster=EventBroadcaster(),
        subject_store=InMemorySubjectStore(),
    )
    return TestClient(create_app(state)), state.subject_store


def _challenge(client: TestClient, audience: str = REGISTER_AUDIENCE, subject: str | None = None) -> str:
    body: dict[str, object] = {"audience": audience}
    if subject is not None:
        body["subject"] = subject
    res = client.post("/v1/subject/challenge", json=body)
    assert res.status_code == 200, res.text
    return res.json()["nonce"]


def _envelope(document, keypair, nonce: str, *, memory_root: str = MEMORY_ROOT, kid: str = "subject-1"):
    return build_registration_envelope(
        document,
        subject_keypair=keypair,
        subject_kid=kid,
        nonce=nonce,
        memory_root=memory_root,
    )


def test_open_registration_roundtrips(client_and_store):
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    nonce = _challenge(client)

    res = client.post("/v1/subject/register", json={"envelope": _envelope(doc, subject_key, nonce)})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["subject"] == doc.subject
    assert body["version"] == 1
    assert body["guardian"] is None
    assert body["memory_root"] == MEMORY_ROOT

    resolved = client.get(f"/v1/subject/{doc.subject}")
    assert resolved.status_code == 200
    assert resolved.json()["document"]["subject"] == doc.subject
    assert resolved.json()["document"]["keys"][0]["kid"] == "subject-1"


def test_registration_carries_the_tenant(client_and_store):
    """The tenant is signed in the envelope and round-trips through the store."""
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    envelope = build_registration_envelope(
        doc,
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce=_challenge(client),
        memory_root=MEMORY_ROOT,
        tenant_id="jacob-v-universe-org",
    )
    res = client.post("/v1/subject/register", json={"envelope": envelope})
    assert res.status_code == 201, res.text
    assert res.json()["tenant_id"] == "jacob-v-universe-org"

    resolved = client.get(f"/v1/subject/{doc.subject}")
    assert resolved.status_code == 200
    assert resolved.json()["tenant_id"] == "jacob-v-universe-org"


def test_registration_without_a_memory_root_is_refused(client_and_store):
    """The gate the whole requirement rests on: no committed memory, no subject."""
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    nonce = _challenge(client)
    res = client.post(
        "/v1/subject/register", json={"envelope": _envelope(doc, subject_key, nonce, memory_root="0" * 64)}
    )
    assert res.status_code == 401
    assert "memory_root is zero" in res.json()["error"]
    assert client.get(f"/v1/subject/{doc.subject}").status_code == 404


def test_registration_nonce_is_single_use_across_subjects(client_and_store):
    """A captured envelope must not become a registration for a different subject."""
    client, _ = client_and_store
    first_doc, first_key = IdentityDocument.create()
    nonce = _challenge(client)
    assert client.post(
        "/v1/subject/register", json={"envelope": _envelope(first_doc, first_key, nonce)}
    ).status_code == 201

    second_doc, second_key = IdentityDocument.create()
    replay = client.post(
        "/v1/subject/register", json={"envelope": _envelope(second_doc, second_key, nonce)}
    )
    assert replay.status_code == 409
    assert "already used" in replay.json()["error"]
    assert client.get(f"/v1/subject/{second_doc.subject}").status_code == 404


def test_registration_from_an_unknown_nonce_is_refused(client_and_store):
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    res = client.post(
        "/v1/subject/register", json={"envelope": _envelope(doc, subject_key, "not-a-real-nonce")}
    )
    assert res.status_code == 409


def test_envelope_addressed_to_another_audience_is_refused(client_and_store):
    """A registration envelope addressed elsewhere must not be accepted here."""
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    envelope = build_registration_envelope(
        doc,
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce=_challenge(client, audience="integrity:somewhere-else"),
        memory_root=MEMORY_ROOT,
        audience="integrity:somewhere-else",
    )
    res = client.post("/v1/subject/register", json={"envelope": envelope})
    assert res.status_code == 401


def test_nonce_issued_for_another_audience_cannot_be_spent(client_and_store):
    """A nonce is bound to the audience it was issued for, not just to a string."""
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    nonce = _challenge(client, audience="integrity:somewhere-else")
    res = client.post("/v1/subject/register", json={"envelope": _envelope(doc, subject_key, nonce)})
    assert res.status_code == 409


def test_tampered_body_is_refused(client_and_store):
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    nonce = _challenge(client)
    envelope = _envelope(doc, subject_key, nonce)
    envelope["body"] = {**envelope["body"], "memory_root": "cd" * 32}
    res = client.post("/v1/subject/register", json={"envelope": envelope})
    assert res.status_code == 401


def test_registration_without_a_subject_role_key_is_refused(client_and_store):
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    authorize_record, _ = new_key(KeyRole.AUTHORIZE, kid="auth-1")
    envelope = _envelope(doc, subject_key, _challenge(client))
    # Swap the key set for one that has no subject-role key, leaving the signature intact.
    envelope["body"] = {**envelope["body"], "keys": [authorize_record.to_dict()]}
    res = client.post("/v1/subject/register", json={"envelope": envelope})
    assert res.status_code == 401


def test_reregistering_the_identical_document_is_idempotent(client_and_store):
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    first = client.post(
        "/v1/subject/register", json={"envelope": _envelope(doc, subject_key, _challenge(client))}
    )
    assert first.status_code == 201
    # A fresh nonce, identical content: the Oracle returns the stored record, no conflict.
    second = client.post(
        "/v1/subject/register", json={"envelope": _envelope(doc, subject_key, _challenge(client))}
    )
    assert second.status_code == 200
    assert second.json()["subject"] == doc.subject


def test_rotating_a_key_keeps_the_subject_and_bumps_the_version(client_and_store):
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    assert client.post(
        "/v1/subject/register", json={"envelope": _envelope(doc, subject_key, _challenge(client))}
    ).status_code == 201

    authorize_record, _ = new_key(KeyRole.AUTHORIZE, kid="auth-1")
    update = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce=_challenge(client, audience=DEFAULT_AUDIENCE, subject=doc.subject),
        add=[authorize_record],
        audience=DEFAULT_AUDIENCE,
    )
    res = client.post(f"/v1/subject/{doc.subject}/rotate", json={"envelope": update})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["subject"] == doc.subject
    assert body["version"] == 2
    kids = {key["kid"] for key in body["document"]["keys"]}
    assert kids == {"subject-1", "auth-1"}


def test_a_stale_rotation_cannot_be_replayed(client_and_store):
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    assert client.post(
        "/v1/subject/register", json={"envelope": _envelope(doc, subject_key, _challenge(client))}
    ).status_code == 201

    stale = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce=_challenge(client, audience=DEFAULT_AUDIENCE, subject=doc.subject),
        add=[new_key(KeyRole.AUTHORIZE, kid="auth-1")[0]],
        audience=DEFAULT_AUDIENCE,
    )
    assert client.post(f"/v1/subject/{doc.subject}/rotate", json={"envelope": stale}).status_code == 200

    # Same update, fresh nonce, applied to a document that has already moved on.
    replayed = dict(stale)
    replayed["nonce"] = _challenge(client, audience=DEFAULT_AUDIENCE, subject=doc.subject)
    res = client.post(f"/v1/subject/{doc.subject}/rotate", json={"envelope": replayed})
    assert res.status_code == 401


def test_rotating_an_unknown_subject_is_a_404(client_and_store):
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    update = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce=_challenge(client, audience=DEFAULT_AUDIENCE),
        audience=DEFAULT_AUDIENCE,
    )
    res = client.post(f"/v1/subject/{doc.subject}/rotate", json={"envelope": update})
    assert res.status_code == 404


def test_resolving_an_unknown_subject_is_a_404(client_and_store):
    client, _ = client_and_store
    res = client.get("/v1/subject/did:integrity:agent:aaaaaaaaaaaaaaaaaaaaaaaaaa")
    assert res.status_code == 404


def test_challenge_rejects_an_overlong_ttl(client_and_store):
    client, _ = client_and_store
    res = client.post("/v1/subject/challenge", json={"audience": REGISTER_AUDIENCE, "ttl_secs": 5000})
    assert res.status_code == 400


def test_rotation_with_unknown_nonce_does_not_mutate_the_document(client_and_store):
    """A bad-nonce rotation must be refused *before* persisting (parity with Rust).

    Regression: rotate previously replaced the document first and consumed the
    nonce after, so an unknown nonce returned 409 with the rotation already
    applied — replay protection that reported failure while succeeding.
    """
    client, _ = client_and_store
    doc, subject_key = IdentityDocument.create()
    assert client.post(
        "/v1/subject/register", json={"envelope": _envelope(doc, subject_key, _challenge(client))}
    ).status_code == 201

    update = doc.build_update(
        subject_keypair=subject_key,
        subject_kid="subject-1",
        nonce="not-a-real-nonce",
        add=[new_key(KeyRole.AUTHORIZE, kid="auth-1")[0]],
        audience=DEFAULT_AUDIENCE,
    )
    res = client.post(f"/v1/subject/{doc.subject}/rotate", json={"envelope": update})
    assert res.status_code == 409

    resolved = client.get(f"/v1/subject/{doc.subject}")
    assert resolved.status_code == 200
    assert resolved.json()["version"] == 1
    assert {key["kid"] for key in resolved.json()["document"]["keys"]} == {"subject-1"}
