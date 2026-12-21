"""Subject registration: open, off-chain, gated on a durable memory commitment.

Registration answers one question: *does this subject exist, and does the caller
control a key for it right now?* It is deliberately permissionless — there is no
registrar, no allowlist, and no gas — because the requirement is that anyone who
runs an agent with a durable vault can join.

The durable-memory gate is the price of entry: the registration body must carry a
32-byte, non-zero memory root. An agent that cannot commit to its own memory is
not a continuing subject, so it cannot register.

What this proves, precisely: the caller holds the private key for the subject-role
key named in the body, addressed this request to this Oracle, inside a short
window, and had not spent this nonce before. It does not prove the memory root is
anchored on any chain, that the agent behaves well, or that a human consented.
On-chain anchoring is the optional higher-trust tier recorded in ADR-0004; a
registered subject at this tier is oracle-verified, not chain-verified.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .document import DocumentError, IdentityDocument
from .envelope import (
    EnvelopeError,
    MalformedEnvelope,
    NonceStore,
    VerifiedEnvelope,
    sign_envelope,
    verify_envelope,
)
from .keys import KeyRecord, KeyPolicyError, KeyRole
from .subject import is_subject

REGISTER_TYPE = "identity.register"
REGISTER_AUDIENCE = "integrity:oracle:register"

_ROOT_RE = re.compile(r"^[0-9a-f]{64}$")
ZERO_ROOT = "0" * 64


class RegistrationError(ValueError):
    """A registration envelope is structurally valid but cannot be accepted."""


@dataclass(frozen=True)
class RegistrationResult:
    """A verified registration, ready to persist."""

    document: IdentityDocument
    verified: VerifiedEnvelope
    guardian: str | None
    memory_root: str
    memory_epoch: int
    # Organizational boundary the subject registers into (e.g. jacob-v-universe-org).
    # Optional so existing envelopes stay valid; when present it is signed as part
    # of the body and persisted alongside the subject.
    tenant_id: str | None = None

    @property
    def subject(self) -> str:
        return self.document.subject


def build_registration_envelope(
    document: IdentityDocument,
    *,
    subject_keypair: Any,
    subject_kid: str,
    nonce: str,
    memory_root: str,
    memory_epoch: int = 1,
    guardian: str | None = None,
    tenant_id: str | None = None,
    audience: str = REGISTER_AUDIENCE,
    issued_at: int | None = None,
    lifetime_secs: int = 120,
) -> dict[str, Any]:
    """Build the signed `identity.register` envelope for a genesis document."""
    body = {
        "subject": document.subject,
        "document_digest": document.digest(),
        "keys": [document.keys[kid].to_dict() for kid in sorted(document.keys)],
        "aliases": list(document.aliases),
        "guardian": guardian,
        "memory_root": memory_root.lower(),
        "memory_epoch": int(memory_epoch),
    }
    if tenant_id is not None:
        body["tenant_id"] = tenant_id
    return sign_envelope(
        typ=REGISTER_TYPE,
        subject=document.subject,
        kid=subject_kid,
        role=KeyRole.SUBJECT,
        keypair=subject_keypair,
        audience=audience,
        nonce=nonce,
        body=body,
        issued_at=issued_at,
        lifetime_secs=lifetime_secs,
    )


def verify_registration(
    envelope: dict[str, Any],
    *,
    audience: str = REGISTER_AUDIENCE,
    now: int | None = None,
    require_nonce: bool = False,
    nonce_store: NonceStore | None = None,
    max_skew_secs: int = 120,
) -> RegistrationResult:
    """Verify a registration envelope and return the document it establishes.

    Nonce consumption is split out on purpose. Verification is pure and cheap;
    consuming a nonce is an atomic state change that, in a multi-tenant
    deployment, lives in the database. The caller verifies first and then consumes,
    so an invalid envelope never burns a nonce.
    """
    if envelope.get("typ") != REGISTER_TYPE:
        raise RegistrationError(f"expected envelope type {REGISTER_TYPE!r}, got {envelope.get('typ')!r}")
    body = envelope.get("body")
    if not isinstance(body, dict):
        raise MalformedEnvelope("registration body must be an object")

    subject = body.get("subject")
    if not isinstance(subject, str) or not is_subject(subject):
        raise RegistrationError(
            f"registration body subject {subject!r} is not a v2 subject identifier"
        )
    if envelope.get("sub") != subject:
        raise RegistrationError("envelope subject and body subject disagree")

    raw_keys = body.get("keys")
    if not isinstance(raw_keys, list) or not raw_keys:
        raise RegistrationError("registration body must carry a non-empty key list")
    try:
        keys = {item["kid"]: KeyRecord.from_dict(item) for item in raw_keys}
    except (KeyError, TypeError, KeyPolicyError) as exc:
        raise RegistrationError(f"registration keys are malformed: {exc}") from exc
    if not any(record.role is KeyRole.SUBJECT for record in keys.values()):
        raise RegistrationError("registration must carry at least one subject-role key")

    memory_root = str(body.get("memory_root") or "").lower()
    if not _ROOT_RE.match(memory_root):
        raise RegistrationError("memory_root must be 32 bytes of lowercase hex")
    if memory_root == ZERO_ROOT:
        raise RegistrationError(
            "memory_root is zero: a subject with no committed memory cannot register"
        )
    try:
        memory_epoch = int(body.get("memory_epoch", 1))
    except (TypeError, ValueError) as exc:
        raise RegistrationError("memory_epoch must be an integer") from exc
    if memory_epoch < 1:
        raise RegistrationError("memory_epoch must be >= 1")

    guardian = body.get("guardian")
    if guardian is not None and (not isinstance(guardian, str) or not guardian.startswith("did:integrity:")):
        raise RegistrationError("guardian must be an Integrity DID or null")

    tenant_id = body.get("tenant_id")
    if tenant_id is not None and (not isinstance(tenant_id, str) or not tenant_id.strip()):
        raise RegistrationError("tenant_id must be a non-empty string or null")

    document = IdentityDocument(
        subject=subject,
        created_at=int(envelope.get("iat", 0)),
        updated_at=int(envelope.get("iat", 0)),
        keys=keys,
        aliases=list(body.get("aliases") or []),
    )
    document.validate()

    verified = verify_envelope(
        envelope,
        keys=document.key_set(),
        subject=subject,
        audience=audience,
        nonce_store=nonce_store,
        now=now,
        max_skew_secs=max_skew_secs,
        max_lifetime_secs=600,
        require_nonce=require_nonce,
    )

    return RegistrationResult(
        document=document,
        verified=verified,
        guardian=guardian,
        memory_root=memory_root,
        memory_epoch=memory_epoch,
        tenant_id=tenant_id.strip() if tenant_id else None,
    )


__all__ = [
    "REGISTER_TYPE",
    "REGISTER_AUDIENCE",
    "RegistrationError",
    "RegistrationResult",
    "build_registration_envelope",
    "verify_registration",
    "DocumentError",
    "EnvelopeError",
]
