"""AWS Nitro Enclave COSE_Sign1/CBOR attestation verification (port of `attestation.rs`)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import itertools
from dataclasses import dataclass, field
from datetime import UTC, datetime

import cbor2
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils

COSE_ALG_ES384: int = -35

AWS_NITRO_ROOT_SHA256: str = (
    "641a0321a3e244efe456463195d606317ed7cdcc3c1756e09893f3c68f79bb5b"
)


class AttestationError(ValueError):
    """Raised when an attestation document is structurally malformed or unparseable."""


@dataclass
class AttestationOutcome:
    valid: bool = False
    signature_valid: bool = False
    chain_valid: bool = False
    root_pinned: bool = False
    errors: list[str] = field(default_factory=list)
    module_id: str | None = None
    timestamp_ms: int | None = None
    pcrs: dict[int, str] = field(default_factory=dict)
    public_key: bytes | None = None
    nonce: bytes | None = None
    user_data: bytes | None = None


def pem_to_der(pem: str) -> bytes | None:
    body = "".join(line for line in pem.splitlines() if not line.startswith("-----")).strip()
    if not body:
        return None
    try:
        return base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        return None


def _verify_es384(leaf: x509.Certificate, message: bytes, signature: bytes) -> bool:
    """Verify COSE ES384 raw fixed-width `r || s` (96B for P-384) against leaf cert."""
    if len(signature) != 96:
        return False
    pubkey = leaf.public_key()
    if not isinstance(pubkey, ec.EllipticCurvePublicKey):
        return False
    r = int.from_bytes(signature[:48], "big")
    s = int.from_bytes(signature[48:], "big")
    der_sig = utils.encode_dss_signature(r, s)
    try:
        pubkey.verify(der_sig, message, ec.ECDSA(hashes.SHA384()))
        return True
    except (InvalidSignature, ValueError):
        return False


def _verify_cert_signed_by(subject: x509.Certificate, issuer: x509.Certificate) -> bool:
    pubkey = issuer.public_key()
    if not isinstance(pubkey, ec.EllipticCurvePublicKey):
        return False
    hash_alg = subject.signature_hash_algorithm
    if hash_alg is None:
        return False
    try:
        pubkey.verify(subject.signature, subject.tbs_certificate_bytes, ec.ECDSA(hash_alg))
        return True
    except (InvalidSignature, ValueError):
        return False


def verify_nitro_attestation(
    document: bytes,
    root_pem: str,
    enforce_validity_period: bool,
) -> AttestationOutcome:
    """Verify a raw AWS Nitro Enclave COSE_Sign1/CBOR attestation document."""
    out = AttestationOutcome()

    try:
        cose = cbor2.loads(document)
    except Exception as exc:
        raise AttestationError(f"not valid CBOR: {exc}") from exc

    if isinstance(cose, cbor2.CBORTag) and cose.tag == 18:
        arr = cose.value
    else:
        arr = cose

    if not isinstance(arr, list) or len(arr) != 4:
        raise AttestationError(f"expected a 4-element COSE_Sign1 array: {type(arr).__name__}")

    protected_bstr, _unprotected, payload_bstr, signature = arr
    if not isinstance(protected_bstr, bytes):
        raise AttestationError("protected header not a bstr")
    if not isinstance(payload_bstr, bytes):
        raise AttestationError("payload not a bstr")
    if not isinstance(signature, bytes):
        raise AttestationError("signature not a bstr")

    try:
        protected = cbor2.loads(protected_bstr)
    except Exception as exc:
        raise AttestationError(f"not valid CBOR: {exc}") from exc

    alg = protected.get(1) if isinstance(protected, dict) else None
    if alg != COSE_ALG_ES384:
        out.errors.append(f"unsupported COSE algorithm {alg!r} (expected ES384 / -35)")

    try:
        payload = cbor2.loads(payload_bstr)
    except Exception as exc:
        raise AttestationError(f"not valid CBOR: {exc}") from exc

    if not isinstance(payload, dict):
        raise AttestationError("payload is not a map")

    leaf_der = payload.get("certificate")
    if not isinstance(leaf_der, bytes):
        raise AttestationError("attestation payload missing required field: certificate")

    cabundle_raw = payload.get("cabundle")
    if not isinstance(cabundle_raw, list):
        raise AttestationError("attestation payload missing required field: cabundle")
    cabundle = [entry for entry in cabundle_raw if isinstance(entry, bytes)]

    if isinstance(payload.get("module_id"), str):
        out.module_id = payload["module_id"]
    if isinstance(payload.get("timestamp"), int) and payload["timestamp"] >= 0:
        out.timestamp_ms = payload["timestamp"]
    if isinstance(payload.get("public_key"), bytes):
        out.public_key = payload["public_key"]
    if isinstance(payload.get("nonce"), bytes):
        out.nonce = payload["nonce"]
    if isinstance(payload.get("user_data"), bytes):
        out.user_data = payload["user_data"]

    pcrs_raw = payload.get("pcrs")
    if isinstance(pcrs_raw, dict):
        for k, v in pcrs_raw.items():
            if isinstance(k, int) and k >= 0 and isinstance(v, bytes):
                out.pcrs[k] = v.hex()

    try:
        leaf = x509.load_der_x509_certificate(leaf_der)
    except Exception as exc:
        raise AttestationError(f"certificate parse failed: leaf: {exc}") from exc

    # Sig_structure = ["Signature1", body_protected, external_aad, payload] (RFC 8152 §4.4)
    to_be_signed = cbor2.dumps(["Signature1", protected_bstr, b"", payload_bstr])
    out.signature_valid = _verify_es384(leaf, to_be_signed, signature)
    if not out.signature_valid:
        out.errors.append("COSE signature did not verify against the leaf certificate")

    # Root pinning against AWS Nitro Root G1
    root_ok = (
        bool(cabundle) and hashlib.sha256(cabundle[0]).hexdigest() == AWS_NITRO_ROOT_SHA256
    )
    out.root_pinned = root_ok
    if not out.root_pinned:
        out.errors.append(
            "cabundle[0] is not AWS's published Nitro root CA (fingerprint mismatch)"
        )

    bundled_der = pem_to_der(root_pem)
    if bundled_der is not None:
        if hashlib.sha256(bundled_der).hexdigest() != AWS_NITRO_ROOT_SHA256:
            out.errors.append("bundled trust-root PEM does not match the pinned fingerprint")
            out.root_pinned = False
    else:
        out.errors.append("bundled trust-root PEM could not be parsed")
        out.root_pinned = False

    # Chain walk (root-first -> leaf)
    chain: list[x509.Certificate] = []
    for i, der in enumerate(cabundle):
        try:
            chain.append(x509.load_der_x509_certificate(der))
        except ValueError as exc:
            out.errors.append(f"cabundle[{i}] parse failed: {exc}")
            out.chain_valid = False
    chain.append(leaf)

    chain_valid = len(chain) >= 2
    for issuer, subject in itertools.pairwise(chain):
        if not _verify_cert_signed_by(subject, issuer):
            chain_valid = False
            out.errors.append(
                f"certificate chain broken: {subject.subject.rfc4514_string()} "
                f"is not signed by {issuer.subject.rfc4514_string()}"
            )

    if enforce_validity_period:
        now = datetime.now(UTC)
        for cert in chain:
            nb = cert.not_valid_before_utc
            na = cert.not_valid_after_utc
            if now < nb or now > na:
                chain_valid = False
                out.errors.append(
                    f"certificate {cert.subject.rfc4514_string()} is outside its validity period"
                )

    out.chain_valid = chain_valid
    out.valid = (
        out.signature_valid and out.chain_valid and out.root_pinned and len(out.errors) == 0
    )
    return out


def generate_attestation_unsupported() -> AttestationError:
    return AttestationError(
        "generating a Nitro attestation document requires running inside a real "
        "Nitro Enclave with NSM access; this is a hardware requirement, not a "
        "missing feature, and is deliberately not stubbed"
    )
