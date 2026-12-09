"""Off-chain agent registration: proof of possession without gas (port of `offchain_registration.rs`)."""

from __future__ import annotations

import hashlib

from integrity_oracle.crypto import canonical_json_bytes
from integrity_oracle.crypto.ed25519 import (
    Ed25519Error,
    verify_ed25519_signature,
)
from integrity_oracle.crypto.ed25519 import (
    MalformedPublicKeyError as Ed25519MalformedPk,
)
from integrity_oracle.crypto.suites import (
    MalformedPublicKeyError as SuiteMalformedPk,
)
from integrity_oracle.crypto.suites import (
    SuiteError,
    SuiteKind,
    compute_did_fingerprint,
    decode_multibase_pubkey,
    verify_raw,
)

DOMAIN: str = "integrity.agent.register.offchain.v1"
MODULAR_DOMAIN: str = "integrity.agent.register.offchain.v2"
DID_PREFIX: str = "did:integrity:"
MAX_SKEW_SECS: int = 300
OFFCHAIN_TIER: int = 1


class ProofError(ValueError):
    """Base error for off-chain registration proof verification."""


class MalformedDidError(ProofError):
    def __init__(self) -> None:
        super().__init__("did must be 'did:integrity:' followed by 64 lowercase hex characters")


class MalformedPubkeyError(ProofError):
    def __init__(self) -> None:
        super().__init__("ed25519_pubkey_hex must be 32 bytes of hex")


class DidKeyMismatchError(ProofError):
    def __init__(self) -> None:
        super().__init__("did does not match sha256(ed25519_pubkey)")


class StaleProofError(ProofError):
    def __init__(self) -> None:
        super().__init__(f"timestamp is outside the accepted {MAX_SKEW_SECS}s window")


class MalformedSignatureError(ProofError):
    def __init__(self) -> None:
        super().__init__("signature is malformed")


class BadSignatureError(ProofError):
    def __init__(self) -> None:
        super().__init__("signature does not verify")


def normalize_hex(h: str) -> str:
    return h.removeprefix("0x").lower()


def _parse_did_fingerprint(did: str) -> str:
    if not did.startswith(DID_PREFIX):
        raise MalformedDidError()
    fp = did[len(DID_PREFIX) :]
    if len(fp) != 64 or not all(c in "0123456789abcdef" for c in fp):
        raise MalformedDidError()
    return fp


def signing_message(did: str, pubkey_hex: str, timestamp: int) -> bytes:
    return canonical_json_bytes(
        {
            "did": did,
            "domain": DOMAIN,
            "ed25519_pubkey_hex": normalize_hex(pubkey_hex),
            "timestamp": timestamp,
        }
    )


def modular_signing_message(did: str, pubkey_multibase: str, timestamp: int) -> bytes:
    return canonical_json_bytes(
        {
            "did": did,
            "domain": MODULAR_DOMAIN,
            "pubkey_multibase": pubkey_multibase,
            "timestamp": timestamp,
        }
    )


def verify_modular_proof(
    did: str,
    pubkey_multibase: str,
    timestamp: int,
    signature_hex: str,
    now: int,
) -> bytes:
    fingerprint = _parse_did_fingerprint(did)
    try:
        suite, multicodec_prefixed, raw_pubkey = decode_multibase_pubkey(pubkey_multibase)
        expected_fp = compute_did_fingerprint(suite, raw_pubkey)
    except SuiteError as exc:
        raise MalformedPubkeyError() from exc

    if expected_fp != fingerprint:
        raise DidKeyMismatchError()

    if abs(now - timestamp) > MAX_SKEW_SECS:
        raise StaleProofError()

    try:
        sig_bytes = bytes.fromhex(normalize_hex(signature_hex))
    except ValueError as exc:
        raise MalformedSignatureError() from exc

    message = modular_signing_message(did, pubkey_multibase, timestamp)
    try:
        ok = verify_raw(suite, raw_pubkey, message, sig_bytes)
    except SuiteMalformedPk as exc:
        raise MalformedPubkeyError() from exc
    except SuiteError as exc:
        raise MalformedSignatureError() from exc

    if not ok:
        raise BadSignatureError()
    return raw_pubkey if suite == SuiteKind.ED25519 else multicodec_prefixed


def verify_proof(
    did: str,
    pubkey_hex: str,
    timestamp: int,
    signature_hex: str,
    now: int,
) -> bytes:
    fingerprint = _parse_did_fingerprint(did)
    pubkey_norm = normalize_hex(pubkey_hex)
    try:
        pubkey = bytes.fromhex(pubkey_norm)
    except ValueError as exc:
        raise MalformedPubkeyError() from exc
    if len(pubkey) != 32:
        raise MalformedPubkeyError()

    if hashlib.sha256(pubkey).hexdigest() != fingerprint:
        raise DidKeyMismatchError()

    if abs(now - timestamp) > MAX_SKEW_SECS:
        raise StaleProofError()

    message = signing_message(did, pubkey_norm, timestamp)
    try:
        ok = verify_ed25519_signature(message, signature_hex, pubkey_norm)
    except Ed25519MalformedPk as exc:
        raise MalformedPubkeyError() from exc
    except Ed25519Error as exc:
        raise MalformedSignatureError() from exc

    if not ok:
        raise BadSignatureError()
    return pubkey
