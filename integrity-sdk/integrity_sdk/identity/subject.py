"""Durable subject identity for Integrity v2.

A **subject** is the logical agent: the thing that persists. A **key** is
something the subject controls for a while. They are different objects, and
conflating them is the defect this module exists to remove.

The v1 identifier `did:integrity:<64-hex>` is `sha256(public key)`. That is a
*key* identifier wearing a subject's clothes: rotating the key changes the
identity, so the protocol cannot honour its own rule that key rotation MUST NOT
drop identity, and every anchored credential bound to the old string becomes
orphaned. A subject identifier must instead be unlinkable to any key, so it can
outlive every key the subject will ever use.

Format::

    did:integrity:agent:<26 lowercase base32 chars>      # 128 random bits

The `agent` segment is deliberate: it cannot collide with the legacy 64-hex
key-derived form, so both can coexist and a parser can tell you which trust
model it is looking at. Legacy identifiers are still accepted by
:func:`is_legacy_key_did` and reported honestly as non-rotatable, never silently
promoted to subjects.
"""
from __future__ import annotations

import base64
import re
import secrets
from typing import Final

SUBJECT_PREFIX: Final = "did:integrity:agent:"
SUBJECT_BYTES: Final = 16

_SUBJECT_RE = re.compile(r"^did:integrity:agent:([a-z2-7]{26})$")
_LEGACY_KEY_DID_RE = re.compile(r"^did:integrity:[0-9a-f]{64}$")


class SubjectIdError(ValueError):
    """A string is not a well-formed Integrity subject identifier."""


def new_subject() -> str:
    """Return a fresh 128-bit subject identifier.

    Random rather than derived, so that no key, key lineage, or public value can
    be used to recompute or precompute it.
    """
    raw = secrets.token_bytes(SUBJECT_BYTES)
    return SUBJECT_PREFIX + base64.b32encode(raw).decode("ascii").rstrip("=").lower()


def is_subject(did: str) -> bool:
    """True when `did` is a well-formed v2 subject identifier."""
    return bool(_SUBJECT_RE.match(did or ""))


def is_legacy_key_did(did: str) -> bool:
    """True when `did` is a v1 key-derived identifier (`sha256(pubkey)`).

    Such an identifier is a verification-key pointer. It cannot survive key
    rotation and must not be used as a memory scope or an ownership record.
    """
    return bool(_LEGACY_KEY_DID_RE.match(did or ""))


def parse_subject(did: str) -> bytes:
    """Return the 16 raw bytes encoded in a subject identifier."""
    match = _SUBJECT_RE.match(did or "")
    if not match:
        raise SubjectIdError(
            f"not an Integrity subject identifier: {did!r}; expected "
            f"{SUBJECT_PREFIX}<26 base32 chars>"
        )
    body = match.group(1).upper()
    raw = base64.b32decode(body + "=" * (-len(body) % 8))
    if len(raw) != SUBJECT_BYTES:
        raise SubjectIdError(f"subject identifier {did!r} encodes {len(raw)} bytes")
    return raw


def describe(did: str) -> str:
    """Classify an identifier string: `subject`, `legacy_key_did`, or `unknown`."""
    if is_subject(did):
        return "subject"
    if is_legacy_key_did(did):
        return "legacy_key_did"
    return "unknown"
