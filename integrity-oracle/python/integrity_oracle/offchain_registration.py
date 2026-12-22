"""Off-chain agent registration: proof of possession without gas.

Matches offchain_registration.rs.
"""

from __future__ import annotations

import hashlib
import hmac
import time

from integrity_oracle.crypto import canonical_json_bytes
from integrity_oracle.crypto.ed25519 import Ed25519Error, verify_ed25519_signature
from integrity_oracle.crypto.suites import (
    SuiteError,
    SuiteKind,
    compute_did_fingerprint,
    decode_multibase_pubkey,
    verify_raw,
)

DOMAIN = "integrity.agent.register.offchain.v1"
MODULAR_DOMAIN = "integrity.agent.register.offchain.v2"
# Domain tag for the POST /v1/xns/claim proof; the signed statement also binds the
# claimed handle, so a proof cannot be replayed for a different handle.
XNS_CLAIM_DOMAIN = "integrity.xns.claim.v1"
DID_PREFIX = "did:integrity:"
MAX_SKEW_SECS = 300
OFFCHAIN_TIER = 1
# Header carrying the operator-issued registration invite token. Compared as a
# SHA-256 digest in constant time; never logged. Mirrors Rust handlers.rs.
INVITE_TOKEN_HEADER = "x-registration-invite-token"


class ProofError(Exception):
    """Off-chain registration proof error."""


class MalformedDidError(ProofError):
    pass


class MalformedPubkeyError(ProofError):
    pass


class DidKeyMismatchError(ProofError):
    pass


class StaleError(ProofError):
    pass


class MalformedSignatureError(ProofError):
    pass


from pydantic import BaseModel, Field


class BadSignatureError(ProofError):
    pass


class OffchainRegisterRequest(BaseModel):
    """Request model for off-chain registration."""

    did: str
    ed25519_pubkey_hex: str = ""
    pubkey_multibase: str | None = None
    timestamp: int = 0
    signature: str = ""
    did_document: dict | None = None
    handle: str | None = None
    # Organizational boundary the agent registers into (e.g. jacob-v-universe-org).
    # Carried into the stored DID document and the fleet listing filter.
    tenant_id: str | None = None


def valid_identity_document(doc: dict | None, did: str) -> bool:
    """A DID document is an identity anchor only when its `id` matches the DID and
    it carries a verificationMethod entry (object with id and type)."""
    if not isinstance(doc, dict) or doc.get("id") != did:
        return False
    methods = doc.get("verificationMethod")
    if not isinstance(methods, list):
        return False
    return any(
        isinstance(m, dict)
        and isinstance(m.get("id"), str)
        and bool(m["id"])
        and isinstance(m.get("type"), str)
        and bool(m["type"])
        for m in methods
    )


def invite_token_matches(presented: str | None, expected_sha256: str | None) -> bool:
    """Constant-time invite check over SHA-256 digests. No configured token =>
    never matches."""
    if not presented or not expected_sha256:
        return False
    digest = hashlib.sha256(presented.encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, expected_sha256)


def identity_gate_satisfied(
    req: OffchainRegisterRequest,
    invite_token: str | None,
    *,
    require_identity_doc: bool,
    invite_token_sha256: str | None,
) -> bool:
    return (
        not require_identity_doc
        or valid_identity_document(req.did_document, req.did)
        or bool(req.handle)
        or invite_token_matches(invite_token, invite_token_sha256)
    )


async def precheck_offchain_registration(
    limiter: any,
    limit_per_minute: int,
    req: OffchainRegisterRequest,
    now: int,
    *,
    require_identity_doc: bool = True,
    invite_token: str | None = None,
    invite_token_sha256: str | None = None,
    client_ip: str = "unknown",
    per_ip_limit_per_minute: int = 10,
) -> bytes:
    """Per-IP + global rate limits, handle syntax, identity gate, then proof.

    Mirrors Rust `precheck_offchain_registration`: a bare registration (no valid
    DID document, handle, or invite token) is 403 when the gate is on.
    """
    from integrity_oracle.error import (
        BadRequestError,
        ProofRejectedError,
        RateLimitedError,
        RegistrationForbiddenError,
    )

    if limiter is not None:
        bucket = now // 60
        ip_count = await limiter.hit(f"ratelimit:register:offchain:ip:{client_ip}", bucket)
        if ip_count > per_ip_limit_per_minute:
            raise RateLimitedError()
        count = await limiter.hit("ratelimit:register:offchain", bucket)
        if count > limit_per_minute:
            raise RateLimitedError()

    if req.handle:
        from integrity_oracle.handlers.xns import validate_xns_handle
        try:
            validate_xns_handle(req.handle)
        except Exception as exc:
            raise BadRequestError(str(exc))

    if not identity_gate_satisfied(
        req,
        invite_token,
        require_identity_doc=require_identity_doc,
        invite_token_sha256=invite_token_sha256,
    ):
        raise RegistrationForbiddenError(
            "bare off-chain registration is not accepted: supply a DID document "
            "whose id matches the DID with a verificationMethod, a valid handle, "
            "or a registration invite token"
        )

    try:
        if req.pubkey_multibase:
            return verify_modular_proof(
                req.did,
                req.pubkey_multibase,
                req.timestamp,
                req.signature,
                now=now,
            )
        else:
            return verify_proof(
                req.did,
                req.ed25519_pubkey_hex,
                req.timestamp,
                req.signature,
                now=now,
            )
    except ProofError as e:
        raise ProofRejectedError(str(e))



def normalize_hex(h: str) -> str:
    """Lowercase, 0x-stripped hex string."""
    if h.startswith("0x") or h.startswith("0X"):
        h = h[2:]
    return h.lower()


def signing_message(did: str, pubkey_hex: str, timestamp: int) -> bytes:
    """The canonical RFC 8785 JSON bytes a client signs."""
    return canonical_json_bytes(
        {
            "did": did,
            "domain": DOMAIN,
            "ed25519_pubkey_hex": normalize_hex(pubkey_hex),
            "timestamp": timestamp,
        }
    )


def modular_signing_message(did: str, pubkey_multibase: str, timestamp: int) -> bytes:
    """The canonical RFC 8785 JSON bytes a modular-suite client signs."""
    return canonical_json_bytes(
        {
            "did": did,
            "domain": MODULAR_DOMAIN,
            "pubkey_multibase": pubkey_multibase,
            "timestamp": timestamp,
        }
    )


def xns_claim_signing_message(
    agent_id: str, handle: str, pubkey_hex: str, timestamp: int
) -> bytes:
    """The exact bytes an XNS-claim client signs (Ed25519 form)."""
    return canonical_json_bytes(
        {
            "agent_id": agent_id,
            "domain": XNS_CLAIM_DOMAIN,
            "ed25519_pubkey_hex": normalize_hex(pubkey_hex),
            "handle": handle,
            "timestamp": timestamp,
        }
    )


def xns_claim_modular_signing_message(
    agent_id: str, handle: str, pubkey_multibase: str, timestamp: int
) -> bytes:
    """The exact bytes a modular-suite XNS-claim client signs (same domain; the
    pubkey field name distinguishes the two encodings)."""
    return canonical_json_bytes(
        {
            "agent_id": agent_id,
            "domain": XNS_CLAIM_DOMAIN,
            "handle": handle,
            "pubkey_multibase": pubkey_multibase,
            "timestamp": timestamp,
        }
    )


def verify_proof(
    did: str,
    pubkey_hex: str,
    timestamp: int,
    signature_hex: str,
    now: int | None = None,
) -> bytes:
    """Verifies an off-chain registration proof and returns raw 32-byte pubkey."""
    return _verify_proof_over(
        did, pubkey_hex, timestamp, signature_hex, now,
        signing_message(did, pubkey_hex, timestamp),
    )


def verify_xns_claim_proof(
    agent_id: str,
    handle: str,
    pubkey_hex: str,
    timestamp: int,
    signature_hex: str,
    now: int | None = None,
) -> bytes:
    """Verifies an Ed25519 XNS claim proof over the handle-binding statement."""
    return _verify_proof_over(
        agent_id, pubkey_hex, timestamp, signature_hex, now,
        xns_claim_signing_message(agent_id, handle, pubkey_hex, timestamp),
    )


def _verify_proof_over(
    did: str,
    pubkey_hex: str,
    timestamp: int,
    signature_hex: str,
    now: int | None,
    msg: bytes,
) -> bytes:
    if now is None:
        now = int(time.time())

    if not did.startswith(DID_PREFIX):
        raise MalformedDidError("did must start with 'did:integrity:'")

    fingerprint = did[len(DID_PREFIX) :]
    if len(fingerprint) != 64 or not all(c in "0123456789abcdef" for c in fingerprint):
        raise MalformedDidError("did must contain 64 lowercase hex characters")

    pubkey_norm = normalize_hex(pubkey_hex)
    try:
        pubkey = bytes.fromhex(pubkey_norm)
    except ValueError as e:
        raise MalformedPubkeyError("invalid pubkey hex") from e

    if len(pubkey) != 32:
        raise MalformedPubkeyError("ed25519 pubkey must be 32 bytes")

    if hashlib.sha256(pubkey).hexdigest() != fingerprint:
        raise DidKeyMismatchError("did does not match sha256(ed25519_pubkey)")

    if abs(now - timestamp) > MAX_SKEW_SECS:
        raise StaleError(f"timestamp is outside the accepted {MAX_SKEW_SECS}s window")

    try:
        valid = verify_ed25519_signature(msg, signature_hex, pubkey_norm)
        if not valid:
            raise BadSignatureError("signature does not verify")
        return pubkey
    except Ed25519Error as e:
        raise MalformedSignatureError("malformed signature") from e


def verify_modular_proof(
    did: str,
    pubkey_multibase: str,
    timestamp: int,
    signature_hex: str,
    now: int | None = None,
) -> bytes:
    """Verifies a modular-suite off-chain registration proof."""
    return _verify_modular_proof_over(
        did, pubkey_multibase, timestamp, signature_hex, now,
        modular_signing_message(did, pubkey_multibase, timestamp),
    )


def verify_xns_claim_modular_proof(
    agent_id: str,
    handle: str,
    pubkey_multibase: str,
    timestamp: int,
    signature_hex: str,
    now: int | None = None,
) -> bytes:
    """Verifies a modular-suite XNS claim proof over the handle-binding statement."""
    return _verify_modular_proof_over(
        agent_id, pubkey_multibase, timestamp, signature_hex, now,
        xns_claim_modular_signing_message(agent_id, handle, pubkey_multibase, timestamp),
    )


def _verify_modular_proof_over(
    did: str,
    pubkey_multibase: str,
    timestamp: int,
    signature_hex: str,
    now: int | None,
    message: bytes,
) -> bytes:
    if now is None:
        now = int(time.time())

    if not did.startswith(DID_PREFIX):
        raise MalformedDidError("did must start with 'did:integrity:'")

    fingerprint = did[len(DID_PREFIX) :]
    if len(fingerprint) != 64 or not all(c in "0123456789abcdef" for c in fingerprint):
        raise MalformedDidError("did must contain 64 lowercase hex characters")

    try:
        suite, multicodec_prefixed, raw_pubkey = decode_multibase_pubkey(pubkey_multibase)
        expected_fp = compute_did_fingerprint(suite, raw_pubkey)
    except Exception as e:
        raise MalformedPubkeyError("cannot decode multibase pubkey") from e

    if expected_fp != fingerprint:
        raise DidKeyMismatchError("did does not match fingerprint")

    if abs(now - timestamp) > MAX_SKEW_SECS:
        raise StaleError(f"timestamp is outside the accepted {MAX_SKEW_SECS}s window")

    sig_norm = normalize_hex(signature_hex)
    try:
        sig_bytes = bytes.fromhex(sig_norm)
    except ValueError as e:
        raise MalformedSignatureError("signature hex is invalid") from e

    try:
        valid = verify_raw(suite, raw_pubkey, message, sig_bytes)
        if not valid:
            raise BadSignatureError("signature does not verify")
        return raw_pubkey if suite == SuiteKind.ED25519 else multicodec_prefixed
    except SuiteError as e:
        raise MalformedSignatureError("verification error") from e
