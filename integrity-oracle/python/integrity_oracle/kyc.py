"""Provider-neutral KYC receipt verification (port of `kyc.rs`)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

OPEN_SOURCE_ASSURANCE_PROFILE: str = "open_source_kyc_v1"
MAX_RECEIPT_LIFETIME_DAYS: int = 365


@dataclass(frozen=True)
class KycChecks:
    document_authenticity: bool
    biometric_liveness: bool
    sanctions_pep_screening: bool


@dataclass(frozen=True)
class KycReceipt:
    provider: str
    opaque_subject_reference: str
    assurance_profile: str
    checks: KycChecks
    verified_at: datetime
    expires_at: datetime
    nonce: str
    signature: str


class KycError(ValueError):
    """Base error for KYC receipt verification."""


class UnsupportedProfileError(KycError):
    def __init__(self) -> None:
        super().__init__("unsupported KYC assurance profile")


class IncompleteChecksError(KycError):
    def __init__(self) -> None:
        super().__init__(
            "complete KYC requires document authenticity, biometric liveness, "
            "and sanctions/PEP screening"
        )


class InvalidSubjectReferenceError(KycError):
    def __init__(self) -> None:
        super().__init__("opaque subject reference must be 8-200 URL-safe characters")


class NonceMismatchError(KycError):
    def __init__(self) -> None:
        super().__init__("receipt nonce does not match the active Oracle challenge")


class InvalidValidityError(KycError):
    def __init__(self) -> None:
        super().__init__("receipt validity window is invalid, expired, or longer than 365 days")


class BadSignatureError(KycError):
    def __init__(self) -> None:
        super().__init__("KYC receipt signature is malformed or invalid")


def receipt_message(agent_did: str, receipt: KycReceipt) -> str:
    return (
        f"integrity-kyc-receipt:v1:{agent_did}:{receipt.provider}:"
        f"{receipt.opaque_subject_reference}:{receipt.assurance_profile}:"
        f"{int(receipt.checks.document_authenticity)}:"
        f"{int(receipt.checks.biometric_liveness)}:"
        f"{int(receipt.checks.sanctions_pep_screening)}:"
        f"{int(receipt.verified_at.timestamp())}:{int(receipt.expires_at.timestamp())}:"
        f"{receipt.nonce}"
    )


def verify_receipt(
    receipt: KycReceipt,
    agent_did: str,
    expected_nonce: str,
    provider_key: bytes,
    now: datetime,
) -> str:
    if receipt.assurance_profile != OPEN_SOURCE_ASSURANCE_PROFILE:
        raise UnsupportedProfileError()
    if not (
        receipt.checks.document_authenticity
        and receipt.checks.biometric_liveness
        and receipt.checks.sanctions_pep_screening
    ):
        raise IncompleteChecksError()

    ref = receipt.opaque_subject_reference
    if not (8 <= len(ref) <= 200) or not all(
        c.isascii() and (c.isalnum() or c in "-_.:") for c in ref
    ):
        raise InvalidSubjectReferenceError()

    if receipt.nonce != expected_nonce:
        raise NonceMismatchError()

    if (
        receipt.verified_at > now + timedelta(minutes=5)
        or receipt.expires_at <= now
        or receipt.expires_at <= receipt.verified_at
        or (receipt.expires_at - receipt.verified_at) > timedelta(days=MAX_RECEIPT_LIFETIME_DAYS)
    ):
        raise InvalidValidityError()

    message = receipt_message(agent_did, receipt)
    try:
        vk = Ed25519PublicKey.from_public_bytes(provider_key)
    except Exception as exc:
        raise BadSignatureError() from exc

    sig_hex = receipt.signature.removeprefix("0x")
    try:
        sig_bytes = bytes.fromhex(sig_hex)
    except ValueError as exc:
        raise BadSignatureError() from exc
    if len(sig_bytes) != 64:
        raise BadSignatureError()

    try:
        vk.verify(sig_bytes, message.encode("utf-8"))
    except InvalidSignature as exc:
        raise BadSignatureError() from exc

    h = hashlib.sha256()
    h.update(message.encode("utf-8"))
    h.update(sig_bytes)
    return h.hexdigest()
