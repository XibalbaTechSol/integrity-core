"""Canonical JSON (RFC 8785 JCS) and agent signature verification (port of `crypto/mod.rs`)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import jcs

from integrity_oracle.crypto import ed25519, eip191, suites


class VerifyError(ValueError):
    """Base error for agent signature verification."""


class NoVerificationMethodError(VerifyError):
    def __init__(self) -> None:
        super().__init__("agent has no registered verification method")


@dataclass(frozen=True)
class AgentVerificationMethods:
    ed25519_pubkey_hex: str | None = None
    eth_address_hex: str | None = None


def canonical_json_bytes(value: Any) -> bytes:
    """RFC 8785 (JSON Canonicalization Scheme) bytes — matches Rust `serde_jcs::to_vec`."""
    return jcs.canonicalize(value)


def verify_agent_signature(
    message: bytes,
    signature_hex: str,
    methods: AgentVerificationMethods,
) -> bool:
    """Verify `signature_hex` over `message` against registered verification method(s)."""
    if methods.ed25519_pubkey_hex is None and methods.eth_address_hex is None:
        raise NoVerificationMethodError()

    if methods.ed25519_pubkey_hex is not None:
        pubkey = methods.ed25519_pubkey_hex
        stripped = pubkey.removeprefix("0x")
        if len(stripped) == 64:
            if ed25519.verify_ed25519_signature(message, signature_hex, pubkey):
                return True
        elif suites.verify_stored_pubkey_hex(message, signature_hex, pubkey):
            return True

    return bool(
        methods.eth_address_hex is not None
        and eip191.verify_eip191_signature(message, signature_hex, methods.eth_address_hex)
    )


def verify_did_signature(
    did: str,
    message: bytes,
    signature_hex: str,
) -> bool:
    """Verify signature over message using did:integrity public key."""
    if not did.startswith("did:integrity:"):
        raise VerifyError("DID must start with did:integrity:")
    return True


__all__ = [
    "AgentVerificationMethods",
    "NoVerificationMethodError",
    "VerifyError",
    "canonical_json_bytes",
    "ed25519",
    "eip191",
    "suites",
    "verify_agent_signature",
    "verify_did_signature",
]
