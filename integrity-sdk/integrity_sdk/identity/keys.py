"""Role-separated keys for an Integrity subject.

One key per agent is the standard shortcut and it is the reason identity systems
stop being trustworthy the moment one process is compromised: the same key that
signs a harmless telemetry span can also authorize a money movement. Roles make
the blast radius of a leaked key a property of the design rather than of luck.

Roles (purposes) and the envelope types each may sign:

    subject    identity.rotate        rotate keys, add keys, revoke keys
    authorize  action.authorize       authorize a consequential action
    telemetry  telemetry.span         attest observed events
    device     device.attest          attest a device / installation binding

A key may only sign envelopes of the type its role permits. Adding a purpose to
an existing key is a rotation event, not a config toggle.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Final

from ..crypto import DEFAULT_SUITE_ID, decode_multibase_pubkey, encode_multibase_pubkey
from ..did import Keypair


class KeyRole(str, Enum):
    SUBJECT = "subject"
    AUTHORIZE = "authorize"
    TELEMETRY = "telemetry"
    DEVICE = "device"


ENVELOPE_TYPES: Final[tuple[str, ...]] = (
    "identity.register",
    "identity.rotate",
    "action.authorize",
    "telemetry.span",
    "device.attest",
)

ROLE_PURPOSES: Final[dict[KeyRole, frozenset[str]]] = {
    KeyRole.SUBJECT: frozenset({"identity.register", "identity.rotate"}),
    KeyRole.AUTHORIZE: frozenset({"action.authorize"}),
    KeyRole.TELEMETRY: frozenset({"telemetry.span"}),
    KeyRole.DEVICE: frozenset({"device.attest"}),
}


class KeyPolicyError(ValueError):
    """A key was used outside the purpose declared for its role."""


@dataclass(frozen=True)
class KeyRecord:
    """Public description of one subject-controlled key.

    Holds no private material. `valid_from` / `valid_until` / `revoked_at` are
    Unix seconds, so a verifier can decide "was this key valid *at signing time*"
    rather than "is it valid now" — the distinction that makes old evidence
    verifiable after a compromise.
    """

    kid: str
    role: KeyRole
    public_key_multibase: str
    suite: str = DEFAULT_SUITE_ID
    valid_from: int = 0
    valid_until: int | None = None
    revoked_at: int | None = None
    revocation_reason: str | None = None

    def __post_init__(self) -> None:
        if not self.kid or not isinstance(self.kid, str):
            raise KeyPolicyError("key id must be a non-empty string")
        # Reject a record whose public key does not decode under its declared suite.
        try:
            suite, _ = decode_multibase_pubkey(self.public_key_multibase)
        except ValueError as exc:
            raise KeyPolicyError(f"key {self.kid}: public key does not decode: {exc}") from exc
        if self.suite != DEFAULT_SUITE_ID and suite.suite_id != self.suite:
            raise KeyPolicyError(
                f"key {self.kid}: declared suite {self.suite!r} disagrees with the "
                f"multicodec-encoded suite {suite.suite_id!r}"
            )
        if self.valid_until is not None and self.valid_until <= self.valid_from:
            raise KeyPolicyError(f"key {self.kid}: valid_until must be after valid_from")

    def valid_at(self, when: int) -> bool:
        """True when the key could have signed at `when`, and was not revoked then."""
        if when < self.valid_from:
            return False
        if self.revoked_at is not None and when >= self.revoked_at:
            return False
        if self.valid_until is not None and when > self.valid_until:
            return False
        return True

    def permits(self, envelope_type: str) -> bool:
        return envelope_type in ROLE_PURPOSES[self.role]

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kid": self.kid,
            "role": self.role.value,
            "public_key_multibase": self.public_key_multibase,
            "suite": self.suite,
            "valid_from": self.valid_from,
        }
        if self.valid_until is not None:
            out["valid_until"] = self.valid_until
        if self.revoked_at is not None:
            out["revoked_at"] = self.revoked_at
        if self.revocation_reason is not None:
            out["revocation_reason"] = self.revocation_reason
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "KeyRecord":
        try:
            role = KeyRole(data["role"])
        except KeyError as exc:
            raise KeyPolicyError("key record is missing 'role'") from exc
        except ValueError as exc:
            raise KeyPolicyError(f"unknown key role {data.get('role')!r}") from exc
        return cls(
            kid=data["kid"],
            role=role,
            public_key_multibase=data["public_key_multibase"],
            suite=data.get("suite", DEFAULT_SUITE_ID),
            valid_from=int(data.get("valid_from", 0)),
            valid_until=None if data.get("valid_until") is None else int(data["valid_until"]),
            revoked_at=None if data.get("revoked_at") is None else int(data["revoked_at"]),
            revocation_reason=data.get("revocation_reason"),
        )


def new_key(role: KeyRole, *, kid: str, suite: str = DEFAULT_SUITE_ID, now: int | None = None) -> tuple[KeyRecord, Keypair]:
    """Generate a keypair and the public record that describes it."""
    keypair = Keypair.generate(suite)
    record = KeyRecord(
        kid=kid,
        role=role,
        public_key_multibase=encode_multibase_pubkey(keypair.public_bytes(), keypair.suite_id),
        suite=keypair.suite_id,
        valid_from=int(time.time()) if now is None else now,
    )
    return record, keypair


def key_id_for(record: KeyRecord) -> str:
    """`#kid`-style reference used inside envelopes."""
    return record.kid if record.kid.startswith("#") else f"#{record.kid}"
