"""Ed25519 signature verification and multibase decoding (port of `crypto/ed25519.rs`)."""

from __future__ import annotations

import base58
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


class Ed25519Error(ValueError):
    """Base error for malformed Ed25519 inputs."""


class BadPublicKeyLengthError(Ed25519Error):
    def __init__(self, actual: int) -> None:
        super().__init__(f"public key must be 32 bytes, got {actual}")
        self.actual = actual


class BadSignatureLengthError(Ed25519Error):
    def __init__(self, actual: int) -> None:
        super().__init__(f"signature must be 64 bytes, got {actual}")
        self.actual = actual


class MalformedPublicKeyError(Ed25519Error):
    pass


class MalformedMultibaseError(Ed25519Error):
    pass


def _strip_0x(s: str) -> str:
    return s.removeprefix("0x")


def verify_ed25519_signature(
    message: bytes,
    signature_hex: str,
    public_key_hex: str,
) -> bool:
    """Verify `signature_hex` (64B) over `message` against `public_key_hex` (32B).

    Returns `False` for a well-formed non-matching signature; raises `Ed25519Error`
    on malformed hex, wrong lengths, or invalid public key bytes.
    """
    try:
        pk_bytes = bytes.fromhex(_strip_0x(public_key_hex))
    except ValueError as exc:
        raise Ed25519Error(f"invalid hex: {exc}") from exc
    if len(pk_bytes) != 32:
        raise BadPublicKeyLengthError(len(pk_bytes))

    try:
        vk = Ed25519PublicKey.from_public_bytes(pk_bytes)
    except Exception as exc:
        raise MalformedPublicKeyError(f"malformed public key: {exc}") from exc

    try:
        sig_bytes = bytes.fromhex(_strip_0x(signature_hex))
    except ValueError as exc:
        raise Ed25519Error(f"invalid hex: {exc}") from exc
    if len(sig_bytes) != 64:
        raise BadSignatureLengthError(len(sig_bytes))

    try:
        vk.verify(sig_bytes, message)
        return True
    except InvalidSignature:
        return False


def decode_multibase_ed25519_pubkey(multibase: str) -> bytes:
    """Decode `z`-prefixed base58btc Ed25519 multibase key (32B raw or 34B `0xed01` prefixed)."""
    if not multibase.startswith("z"):
        raise MalformedMultibaseError("expected base58btc multibase prefix 'z'")
    try:
        decoded = base58.b58decode(multibase[1:])
    except Exception as exc:
        raise MalformedMultibaseError(str(exc)) from exc

    if len(decoded) == 32:
        return decoded
    if len(decoded) == 34 and decoded[0] == 0xED and decoded[1] == 0x01:
        return decoded[2:]
    raise MalformedMultibaseError(
        f"expected 32 raw bytes or 34 bytes with 0xed01 multicodec prefix, got {len(decoded)} bytes"
    )
