"""Provider-neutral KYC receipt verification.

Matches kyc.rs.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

OPEN_SOURCE_ASSURANCE_PROFILE = "open_source_kyc_v1"
MAX_RECEIPT_LIFETIME_DAYS = 365


class KycError(Exception):
    """KYC verification error."""


class UnsupportedProfileError(KycError):
    pass


class IncompleteChecksError(KycError):
    pass


class InvalidSubjectReferenceError(KycError):
    pass


class NonceMismatchError(KycError):
    pass


class InvalidValidityError(KycError):
    pass


class BadSignatureError(KycError):
    pass


@dataclass
class KycChecks:
    document_authenticity: bool
    biometric_liveness: bool
    sanctions_pep_screening: bool


@dataclass
class KycReceipt:
    provider: str
    opaque_subject_reference: str
    assurance_profile: str
    checks: KycChecks
    verified_at: datetime
    expires_at: datetime
    nonce: str
    signature: str


def receipt_message(agent_did: str, receipt: KycReceipt) -> str:
    """Canonical receipt message string matching kyc.rs."""
    return (
        f"integrity-kyc-receipt:v1:{agent_did}:{receipt.provider}:"
        f"{receipt.opaque_subject_reference}:{receipt.assurance_profile}:"
        f"{1 if receipt.checks.document_authenticity else 0}:"
        f"{1 if receipt.checks.biometric_liveness else 0}:"
        f"{1 if receipt.checks.sanctions_pep_screening else 0}:"
        f"{int(receipt.verified_at.timestamp())}:{int(receipt.expires_at.timestamp())}:"
        f"{receipt.nonce}"
    )


def verify_receipt(
    receipt: KycReceipt,
    agent_did: str,
    expected_nonce: str,
    provider_key: bytes,
    now: datetime | None = None,
) -> str:
    """Verifies a KYC receipt and returns its sha256 fingerprint hex."""
    if now is None:
        now = datetime.now(timezone.utc)

    if receipt.assurance_profile != OPEN_SOURCE_ASSURANCE_PROFILE:
        raise UnsupportedProfileError("unsupported KYC assurance profile")

    if (
        not receipt.checks.document_authenticity
        or not receipt.checks.biometric_liveness
        or not receipt.checks.sanctions_pep_screening
    ):
        raise IncompleteChecksError(
            "complete KYC requires document authenticity, biometric liveness, and sanctions/PEP screening"
        )

    ref = receipt.opaque_subject_reference
    if len(ref) < 8 or len(ref) > 200 or not re.match(r"^[a-zA-Z0-9_\-\.:]+$", ref):
        raise InvalidSubjectReferenceError("opaque subject reference must be 8-200 URL-safe characters")

    if receipt.nonce != expected_nonce:
        raise NonceMismatchError("receipt nonce does not match the active Oracle challenge")

    if (
        receipt.verified_at > now + timedelta(minutes=5)
        or receipt.expires_at <= now
        or receipt.expires_at <= receipt.verified_at
        or receipt.expires_at - receipt.verified_at > timedelta(days=MAX_RECEIPT_LIFETIME_DAYS)
    ):
        raise InvalidValidityError("receipt validity window is invalid, expired, or longer than 365 days")

    msg = receipt_message(agent_did, receipt)
    sig_hex = receipt.signature
    if sig_hex.startswith("0x") or sig_hex.startswith("0X"):
        sig_hex = sig_hex[2:]

    try:
        sig_bytes = bytes.fromhex(sig_hex)
        if len(sig_bytes) != 64:
            raise BadSignatureError("signature must be 64 bytes")
        pubkey = Ed25519PublicKey.from_public_bytes(provider_key)
        pubkey.verify(sig_bytes, msg.encode("utf-8"))
    except (ValueError, InvalidSignature) as e:
        raise BadSignatureError("KYC receipt signature is malformed or invalid") from e

    hasher = hashlib.sha256()
    hasher.update(msg.encode("utf-8"))
    hasher.update(sig_bytes)
    return hasher.hexdigest()
