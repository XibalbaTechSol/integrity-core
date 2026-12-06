"""Modular cryptographic signature suites (port of `crypto/suites.rs`, SPEC §3.8, ADR-0003).

Supports:
- `ed25519` (`0xed 0x01`, 32B pk, 64B sig)
- `ml-dsa-44` (`0x90 0x24`, 1312B pk, 2420B sig, NIST FIPS 204 Category 2)
- `ml-dsa-65` (`0x91 0x24`, 1952B pk, 3309B sig, NIST FIPS 204 Category 3)
- `ml-dsa-87` (`0x92 0x24`, 2592B pk, 4627B sig, NIST FIPS 204 Category 5 / CNSA 2.0)
- `hybrid-ed25519-ml-dsa-65` (`0xa0 0x24`, 1984B pk, 3373B sig, strict AND over
  `b"integrity.hybrid.ed25519-mldsa65.v1\\x00" || message`)
"""

from __future__ import annotations

import hashlib
from enum import Enum

import base58
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

HYBRID_TRANSCRIPT_DOMAIN: bytes = b"integrity.hybrid.ed25519-mldsa65.v1\x00"

# RFC 5280 SubjectPublicKeyInfo ASN.1 DER headers for raw NIST FIPS 204 ML-DSA public keys.
_SPKI_PREFIX_ML_DSA_44 = bytes([
    0x30, 0x82, 0x05, 0x32, 0x30, 0x0B, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x03,
    0x11, 0x03, 0x82, 0x05, 0x21, 0x00,
])
_SPKI_PREFIX_ML_DSA_65 = bytes([
    0x30, 0x82, 0x07, 0xB2, 0x30, 0x0B, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x03,
    0x12, 0x03, 0x82, 0x07, 0xA1, 0x00,
])
_SPKI_PREFIX_ML_DSA_87 = bytes([
    0x30, 0x82, 0x0A, 0x32, 0x30, 0x0B, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x03,
    0x13, 0x03, 0x82, 0x0A, 0x21, 0x00,
])


class SuiteKind(Enum):
    ED25519 = "ed25519"
    ML_DSA_44 = "ml-dsa-44"
    ML_DSA_65 = "ml-dsa-65"
    ML_DSA_87 = "ml-dsa-87"
    HYBRID_ED25519_ML_DSA_65 = "hybrid-ed25519-ml-dsa-65"

    def suite_id(self) -> str:
        return self.value

    def multicodec_prefix(self) -> bytes:
        return {
            SuiteKind.ED25519: b"\xed\x01",
            SuiteKind.ML_DSA_44: b"\x90\x24",
            SuiteKind.ML_DSA_65: b"\x91\x24",
            SuiteKind.ML_DSA_87: b"\x92\x24",
            SuiteKind.HYBRID_ED25519_ML_DSA_65: b"\xa0\x24",
        }[self]

    def public_key_bytes(self) -> int:
        return {
            SuiteKind.ED25519: 32,
            SuiteKind.ML_DSA_44: 1312,
            SuiteKind.ML_DSA_65: 1952,
            SuiteKind.ML_DSA_87: 2592,
            SuiteKind.HYBRID_ED25519_ML_DSA_65: 32 + 1952,
        }[self]

    def signature_bytes(self) -> int:
        return {
            SuiteKind.ED25519: 64,
            SuiteKind.ML_DSA_44: 2420,
            SuiteKind.ML_DSA_65: 3309,
            SuiteKind.ML_DSA_87: 4627,
            SuiteKind.HYBRID_ED25519_ML_DSA_65: 64 + 3309,
        }[self]

    @classmethod
    def from_multicodec(cls, prefix: bytes) -> SuiteKind | None:
        return {
            b"\xed\x01": cls.ED25519,
            b"\x90\x24": cls.ML_DSA_44,
            b"\x91\x24": cls.ML_DSA_65,
            b"\x92\x24": cls.ML_DSA_87,
            b"\xa0\x24": cls.HYBRID_ED25519_ML_DSA_65,
        }.get(prefix)


class SuiteError(ValueError):
    """Base error for modular signature suite verification."""


class MalformedMultibaseError(SuiteError):
    pass


class UnsupportedMulticodecError(SuiteError):
    def __init__(self, b0: int, b1: int) -> None:
        super().__init__(f"unsupported multicodec prefix 0x{b0:02x}{b1:02x}")


class BadPublicKeyLengthError(SuiteError):
    def __init__(self, suite: str, expected: int, actual: int) -> None:
        super().__init__(f"invalid {suite} public key length: expected {expected}, got {actual}")


class BadSignatureLengthError(SuiteError):
    def __init__(self, suite: str, expected: int, actual: int) -> None:
        super().__init__(f"invalid {suite} signature length: expected {expected}, got {actual}")


class MalformedPublicKeyError(SuiteError):
    def __init__(self, suite: str, detail: str) -> None:
        super().__init__(f"malformed {suite} public key: {detail}")


def _strip_0x(s: str) -> str:
    return s.removeprefix("0x")


def decode_multibase_pubkey(multibase: str) -> tuple[SuiteKind, bytes, bytes]:
    """Decode `z`-prefixed base58btc multibase string into `(suite, multicodec_bytes, raw_pk)`."""
    if not multibase.startswith("z"):
        raise MalformedMultibaseError("expected base58btc prefix 'z'")
    try:
        decoded = base58.b58decode(multibase[1:])
    except Exception as exc:
        raise MalformedMultibaseError(str(exc)) from exc
    if len(decoded) < 3:
        raise MalformedMultibaseError("multibase key too short")
    prefix = decoded[:2]
    suite = SuiteKind.from_multicodec(prefix)
    if suite is None:
        raise UnsupportedMulticodecError(prefix[0], prefix[1])
    raw = decoded[2:]
    if len(raw) != suite.public_key_bytes():
        raise BadPublicKeyLengthError(suite.suite_id(), suite.public_key_bytes(), len(raw))
    return suite, decoded, raw


def compute_did_fingerprint(suite: SuiteKind, raw_pubkey: bytes) -> str:
    """Compute 64-hex SHA-256 fingerprint for `did:integrity:<fingerprint>`."""
    if len(raw_pubkey) != suite.public_key_bytes():
        raise BadPublicKeyLengthError(suite.suite_id(), suite.public_key_bytes(), len(raw_pubkey))
    if suite == SuiteKind.ED25519:
        return hashlib.sha256(raw_pubkey).hexdigest()
    return hashlib.sha256(suite.multicodec_prefix() + raw_pubkey).hexdigest()


def _verify_mldsa_spki(spki_prefix: bytes, raw_pubkey: bytes, message: bytes, sig_bytes: bytes) -> bool:
    vk = serialization.load_der_public_key(spki_prefix + raw_pubkey)
    try:
        vk.verify(sig_bytes, message)  # type: ignore[call-arg,union-attr]
        return True
    except InvalidSignature:
        return False


def verify_raw(
    suite: SuiteKind,
    raw_pubkey: bytes,
    message: bytes,
    sig_bytes: bytes,
) -> bool:
    """Verify raw `sig_bytes` over `message` under `suite` and `raw_pubkey`."""
    if len(raw_pubkey) != suite.public_key_bytes():
        raise BadPublicKeyLengthError(suite.suite_id(), suite.public_key_bytes(), len(raw_pubkey))
    if len(sig_bytes) != suite.signature_bytes():
        raise BadSignatureLengthError(suite.suite_id(), suite.signature_bytes(), len(sig_bytes))

    if suite == SuiteKind.ED25519:
        try:
            vk = Ed25519PublicKey.from_public_bytes(raw_pubkey)
        except Exception as exc:
            raise MalformedPublicKeyError(suite.suite_id(), str(exc)) from exc
        try:
            vk.verify(sig_bytes, message)
            return True
        except InvalidSignature:
            return False

    if suite == SuiteKind.ML_DSA_44:
        return _verify_mldsa_spki(_SPKI_PREFIX_ML_DSA_44, raw_pubkey, message, sig_bytes)
    if suite == SuiteKind.ML_DSA_65:
        return _verify_mldsa_spki(_SPKI_PREFIX_ML_DSA_65, raw_pubkey, message, sig_bytes)
    if suite == SuiteKind.ML_DSA_87:
        return _verify_mldsa_spki(_SPKI_PREFIX_ML_DSA_87, raw_pubkey, message, sig_bytes)

    if suite == SuiteKind.HYBRID_ED25519_ML_DSA_65:
        try:
            ed_vk = Ed25519PublicKey.from_public_bytes(raw_pubkey[:32])
        except Exception as exc:
            raise MalformedPublicKeyError(suite.suite_id(), str(exc)) from exc
        transcript = HYBRID_TRANSCRIPT_DOMAIN + message
        try:
            ed_vk.verify(sig_bytes[:64], transcript)
            ed_ok = True
        except InvalidSignature:
            ed_ok = False
        pq_ok = _verify_mldsa_spki(_SPKI_PREFIX_ML_DSA_65, raw_pubkey[32:], transcript, sig_bytes[64:])
        return ed_ok and pq_ok

    raise SuiteError(f"unhandled suite {suite}")


def verify_stored_pubkey_hex(
    message: bytes,
    signature_hex: str,
    stored_pubkey_hex: str,
) -> bool:
    """Verify `signature_hex` against stored `BYTEA` hex (32B raw Ed25519 or multicodec-prefixed)."""
    try:
        stored = bytes.fromhex(_strip_0x(stored_pubkey_hex))
        sig_bytes = bytes.fromhex(_strip_0x(signature_hex))
    except ValueError as exc:
        raise SuiteError(f"invalid hex: {exc}") from exc

    if len(stored) == 32:
        return verify_raw(SuiteKind.ED25519, stored, message, sig_bytes)
    if len(stored) < 3:
        raise BadPublicKeyLengthError("unknown", 32, len(stored))
    suite = SuiteKind.from_multicodec(stored[:2])
    if suite is None:
        raise UnsupportedMulticodecError(stored[0], stored[1])
    return verify_raw(suite, stored[2:], message, sig_bytes)
