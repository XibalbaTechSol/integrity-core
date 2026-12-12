"""Signed envelopes: the unit of verification.

A signature alone proves "some key signed these bytes". It does not prove the
message was meant for you, that it is fresh, or that it can only be spent once.
Every failure this module prevents has been seen in practice somewhere:

  no audience      a signature produced for one service is replayed at another
  no nonce         a captured authorization is replayed until it expires
  long expiry      one verification buys hours of impersonation
  loose clock      a captured message is valid inside a wide window
  no body binding  fields are swapped while the signature stays valid
  not-valid-then   a rotated key is judged by today's state, not the signing instant

So a v2 envelope does not wrap a bare payload. It carries:

    v         envelope format version
    typ       what this envelope asserts (see keys.ENVELOPE_TYPES)
    sub       the subject DID (durable) — never a handle, never a key id
    kid       which key signed it (role derives from the key record)
    aud       the verifier this envelope is addressed to (exact match)
    nonce     verifier-issued, single-use, consumed on success
    iat/exp   signing and expiry instants, short-lived, bounded lifetime
    body      the asserted content
    body_hash sha256 of the RFC 8785 canonical form of `body`
    sig       signature over the domain-separated canonical envelope

The signature covers every field above except `sig`, via
`DOMAIN + canonical_bytes(fields)` — so `aud`, `nonce`, `iat`, `exp` and
`body_hash` are all protected, and none of them can be lifted from another
message.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Final, Protocol

from ..core.jcs import canonical_bytes, sha256_hex
from ..crypto import verify_with_multibase
from ..did import Keypair
from .keys import KeyPolicyError, KeyRecord, KeyRole

ENVELOPE_VERSION: Final = "integrity.identity.envelope.v2"
ENVELOPE_DOMAIN: Final = b"integrity.identity.envelope.v2\x00"

DEFAULT_MAX_LIFETIME_SECS: Final = 600
DEFAULT_MAX_SKEW_SECS: Final = 120


class EnvelopeError(Exception):
    """Base class for envelope verification failures.

    `code` is a stable, machine-readable reason so callers can map to HTTP
    status and policy without string matching.
    """

    code = "envelope_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)


class MalformedEnvelope(EnvelopeError):
    code = "malformed_envelope"


class WrongSubject(EnvelopeError):
    code = "wrong_subject"


class WrongAudience(EnvelopeError):
    code = "wrong_audience"


class StaleEnvelope(EnvelopeError):
    code = "stale_envelope"


class EnvelopeNotYetValid(EnvelopeError):
    code = "envelope_not_yet_valid"


class LifetimeExceeded(EnvelopeError):
    code = "lifetime_exceeded"


class UnknownKey(EnvelopeError):
    code = "unknown_key"


class KeyNotPermitted(EnvelopeError):
    code = "key_not_permitted"


class KeyNotValidAtSigningTime(EnvelopeError):
    code = "key_not_valid_at_signing_time"


class BodyHashMismatch(EnvelopeError):
    code = "body_hash_mismatch"


class BadSignature(EnvelopeError):
    code = "bad_signature"


class NonceReplayed(EnvelopeError):
    code = "nonce_replayed"


class NonceStoreUnavailable(EnvelopeError):
    code = "nonce_store_unavailable"


class NonceStore(Protocol):
    """Single-use nonce store.

    `consume` MUST be atomic: it returns True for the first caller presenting a
    nonce and False for every later caller, including concurrent ones.
    """

    def consume(self, nonce: str, *, expires_at: int) -> bool: ...


class InMemoryNonceStore:
    """Thread-safe single-process nonce store.

    Suitable for a single verifier process and tests. A multi-instance
    deployment needs a shared atomic store (Postgres `INSERT ... ON CONFLICT DO
    NOTHING`, Redis `SET NX EX`); using this class there silently disables
    replay protection, so callers must choose deliberately.
    """

    def __init__(self, *, clock: Any = time.time) -> None:
        self._lock = threading.Lock()
        self._seen: dict[str, int] = {}
        self._clock = clock

    def consume(self, nonce: str, *, expires_at: int) -> bool:
        if not nonce:
            raise NonceStoreUnavailable("empty nonce cannot be consumed")
        now = int(self._clock())
        with self._lock:
            for key, exp in list(self._seen.items()):
                if exp <= now:
                    del self._seen[key]
            if nonce in self._seen:
                return False
            self._seen[nonce] = expires_at
            return True


@dataclass(frozen=True)
class VerifiedEnvelope:
    """A verified envelope plus the key that signed it and the instant it was checked."""

    typ: str
    subject: str
    kid: str
    role: KeyRole
    audience: str
    nonce: str
    issued_at: int
    expires_at: int
    body: dict[str, Any]
    body_hash: str
    verified_at: int


def envelope_fields(
    *,
    typ: str,
    subject: str,
    kid: str,
    audience: str,
    nonce: str,
    issued_at: int,
    expires_at: int,
    body: dict[str, Any],
) -> dict[str, Any]:
    """The exact field set that gets signed (everything except `sig`)."""
    return {
        "v": ENVELOPE_VERSION,
        "typ": typ,
        "sub": subject,
        "kid": kid,
        "aud": audience,
        "nonce": nonce,
        "iat": int(issued_at),
        "exp": int(expires_at),
        "body": body,
        "body_hash": sha256_hex(body),
    }


def signing_input(fields: dict[str, Any]) -> bytes:
    return ENVELOPE_DOMAIN + canonical_bytes(fields)


def sign_envelope(
    *,
    typ: str,
    subject: str,
    kid: str,
    role: KeyRole,
    keypair: Keypair,
    audience: str,
    nonce: str,
    body: dict[str, Any],
    issued_at: int | None = None,
    lifetime_secs: int = 120,
) -> dict[str, Any]:
    """Build and sign an envelope. Refuses to sign outside the key's declared purpose."""
    if typ not in {t for purposes in _PURPOSES.values() for t in purposes}:
        raise MalformedEnvelope(f"unknown envelope type {typ!r}")
    if typ not in _PURPOSES[role]:
        raise KeyNotPermitted(
            f"a {role.value} key may not sign {typ!r}; permitted: {sorted(_PURPOSES[role])}"
        )
    if not audience:
        raise MalformedEnvelope("audience is required; an unaddressed envelope is replayable anywhere")
    if not nonce:
        raise MalformedEnvelope("nonce is required")
    iat = int(time.time()) if issued_at is None else int(issued_at)
    fields = envelope_fields(
        typ=typ,
        subject=subject,
        kid=kid,
        audience=audience,
        nonce=nonce,
        issued_at=iat,
        expires_at=iat + int(lifetime_secs),
        body=body,
    )
    signature = keypair.sign(signing_input(fields))
    signed = dict(fields)
    signed["sig"] = signature.hex()
    return signed


def verify_envelope(
    envelope: dict[str, Any],
    *,
    keys: dict[str, KeyRecord],
    subject: str,
    audience: str,
    nonce_store: NonceStore | None = None,
    now: int | None = None,
    max_skew_secs: int = DEFAULT_MAX_SKEW_SECS,
    max_lifetime_secs: int = DEFAULT_MAX_LIFETIME_SECS,
    require_nonce: bool = True,
) -> VerifiedEnvelope:
    """Verify an envelope against the subject's key set.

    Order is deliberate: structural checks, then body binding, then subject and
    audience, then key policy, then the time window, then the signature, and only
    then the nonce. A nonce is never consumed for an envelope that failed a
    cheaper check, so an unauthenticated caller cannot burn a victim's nonces.
    """
    if not isinstance(envelope, dict):
        raise MalformedEnvelope("envelope must be an object")
    required = {"v", "typ", "sub", "kid", "aud", "nonce", "iat", "exp", "body", "body_hash", "sig"}
    missing = sorted(required - set(envelope))
    if missing:
        raise MalformedEnvelope(f"envelope missing fields: {', '.join(missing)}")
    if envelope["v"] != ENVELOPE_VERSION:
        raise MalformedEnvelope(f"unsupported envelope version {envelope['v']!r}")

    typ = envelope["typ"]
    if typ not in {t for purposes in _PURPOSES.values() for t in purposes}:
        raise MalformedEnvelope(f"unknown envelope type {typ!r}")
    if not isinstance(envelope["body"], dict):
        raise MalformedEnvelope("envelope body must be an object")

    recomputed = sha256_hex(envelope["body"])
    if recomputed != envelope["body_hash"]:
        raise BodyHashMismatch(
            f"body_hash {envelope['body_hash']!r} does not match body ({recomputed})"
        )

    if envelope["sub"] != subject:
        raise WrongSubject(f"envelope subject {envelope['sub']!r} is not {subject!r}")
    if envelope["aud"] != audience:
        raise WrongAudience(f"envelope audience {envelope['aud']!r} is not {audience!r}")

    kid = envelope["kid"]
    record = keys.get(kid) or keys.get(kid.lstrip("#"))
    if record is None:
        raise UnknownKey(f"subject {subject!r} has no key {kid!r}")
    if record.role not in _ROLE_BY_PURPOSE.get(typ, set()):
        raise KeyNotPermitted(
            f"key {kid!r} has role {record.role.value!r}, which may not sign {typ!r}"
        )

    check_time = int(time.time()) if now is None else int(now)
    try:
        issued_at = int(envelope["iat"])
        expires_at = int(envelope["exp"])
    except (TypeError, ValueError) as exc:
        raise MalformedEnvelope("iat and exp must be integers") from exc
    if expires_at <= issued_at:
        raise MalformedEnvelope("exp must be after iat")
    if expires_at - issued_at > max_lifetime_secs:
        raise LifetimeExceeded(
            f"envelope lifetime {expires_at - issued_at}s exceeds {max_lifetime_secs}s"
        )
    if issued_at - check_time > max_skew_secs:
        raise EnvelopeNotYetValid(
            f"envelope is dated {issued_at - check_time}s in the future"
        )
    if check_time - issued_at > max_lifetime_secs + max_skew_secs:
        raise StaleEnvelope(f"envelope issued {check_time - issued_at}s ago")
    if check_time > expires_at + max_skew_secs:
        raise StaleEnvelope(f"envelope expired {check_time - expires_at}s ago")

    if not record.valid_at(issued_at):
        raise KeyNotValidAtSigningTime(
            f"key {kid!r} was not valid at signing time {issued_at} "
            f"(valid_from={record.valid_from}, valid_until={record.valid_until}, "
            f"revoked_at={record.revoked_at})"
        )

    fields = {name: envelope[name] for name in required if name != "sig"}
    signature_hex = envelope["sig"]
    try:
        signature = bytes.fromhex(signature_hex)
    except (TypeError, ValueError) as exc:
        raise BadSignature("signature is not hex") from exc
    if not verify_with_multibase(record.public_key_multibase, signing_input(fields), signature):
        raise BadSignature(f"signature does not verify under key {kid!r}")

    nonce = envelope["nonce"]
    if require_nonce:
        if not nonce:
            raise MalformedEnvelope("nonce is required")
        if nonce_store is None:
            raise NonceStoreUnavailable(
                "replay protection requires a nonce store; refusing to verify without one"
            )
        if not nonce_store.consume(nonce, expires_at=expires_at):
            raise NonceReplayed(f"nonce {nonce!r} was already consumed")

    return VerifiedEnvelope(
        typ=typ,
        subject=subject,
        kid=kid,
        role=record.role,
        audience=audience,
        nonce=nonce,
        issued_at=issued_at,
        expires_at=expires_at,
        body=envelope["body"],
        body_hash=recomputed,
        verified_at=check_time,
    )


_PURPOSES: Final[dict[KeyRole, frozenset[str]]] = {
    KeyRole.SUBJECT: frozenset({"identity.rotate"}),
    KeyRole.AUTHORIZE: frozenset({"action.authorize"}),
    KeyRole.TELEMETRY: frozenset({"telemetry.span"}),
    KeyRole.DEVICE: frozenset({"device.attest"}),
}

_ROLE_BY_PURPOSE: Final[dict[str, set[KeyRole]]] = {}
for _role, _types in _PURPOSES.items():
    for _t in _types:
        _ROLE_BY_PURPOSE.setdefault(_t, set()).add(_role)


def issue_challenge(*, audience: str, ttl_secs: int = 120) -> dict[str, Any]:
    """Create a verifier-issued challenge nonce for one envelope.

    A nonce is only meaningful if the verifier created it, bound it to one
    audience, and consumes it exactly once. Client-generated nonces provide no
    replay protection at all.
    """
    import secrets

    issued_at = int(time.time())
    return {
        "aud": audience,
        "nonce": secrets.token_urlsafe(32),
        "iat": issued_at,
        "exp": issued_at + int(ttl_secs),
    }


__all__ = [
    "ENVELOPE_VERSION",
    "ENVELOPE_DOMAIN",
    "EnvelopeError",
    "MalformedEnvelope",
    "WrongSubject",
    "WrongAudience",
    "StaleEnvelope",
    "EnvelopeNotYetValid",
    "LifetimeExceeded",
    "UnknownKey",
    "KeyNotPermitted",
    "KeyNotValidAtSigningTime",
    "BodyHashMismatch",
    "BadSignature",
    "NonceReplayed",
    "NonceStoreUnavailable",
    "NonceStore",
    "InMemoryNonceStore",
    "VerifiedEnvelope",
    "envelope_fields",
    "signing_input",
    "sign_envelope",
    "verify_envelope",
    "issue_challenge",
    "canonical_bytes",
]
