"""
Canonicalization + Ed25519 signature verification for BCC Commitments.

*** RECONCILED against integrity-sdk / integrity-cli (see
docs/INTERFACE_CONTRACT.md §4.2 and the package README's "Integration
reconciliation" #1-2) ***. Two things §4.2 originally left open, now pinned:

  (a) Canonical JSON = RFC 8785 (JSON Canonicalization Scheme / JCS),
      implemented via the `jcs` Python library and the `serde_jcs` Rust crate.
      All components (integrity-sdk, integrity-cli, bcc_middleware, and
      integrity-oracle) now use the same standard, which mandates ECMAScript
      `Number::toString` for floats and raw UTF-8 for non-ASCII — eliminating
      the cross-language divergences that previously caused ~20% signature
      rejection on float-containing payloads.
  (b) The DID fingerprint is `sha256(pubkey)`, NOT the raw public key --
      a real one-way fingerprint, not a self-encoding one. Since a sha256
      digest can't be inverted back to the key it hashed, a verifier
      holding only `agent_id` cannot recover the pubkey needed to check
      `signature`. The commitment therefore carries the agent's own public
      key (`agent_public_key`, multibase, same form as the DID document's
      `publicKeyMultibase`), and this module BINDS it before trusting it:
      `sha256(decoded_pubkey) == agent_id` fingerprint, or reject. That
      binding is what makes trusting a carried key safe -- see
      `public_key_from_commitment` below.
"""

from __future__ import annotations

import hashlib
import json

import base58
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from integrity_sdk.crypto.suites import (
    SignatureSuite,
    compute_did_fingerprint,
    decode_multibase_pubkey,
)

from app.schemas import BCCCommitment

# Multicodec prefix for "ed25519-pub" (0xed, varint) + 0x01 format byte.
_MULTICODEC_ED25519_PUB = bytes([0xED, 0x01])


class _BoundSuiteVerifier:
    """Binds a decoded `(SignatureSuite, pubkey_bytes)` pair to a `.verify(sig, msg)` contract."""

    def __init__(self, suite: SignatureSuite, key_bytes: bytes):
        self.suite = suite
        self.key_bytes = key_bytes

    def verify(self, signature_bytes: bytes, message: bytes) -> None:
        if not self.suite.verify(self.key_bytes, message, signature_bytes):
            raise InvalidSignature(f"{self.suite.suite_id} signature verification failed")


class SignatureVerificationError(Exception):
    """Raised for any reason a commitment's signature can't be trusted."""


def canonical_commitment_bytes(commitment: BCCCommitment) -> bytes:
    """
    Serialize every signed field of the commitment EXCEPT `signature` itself,
    in the canonical form the signature is expected to cover. See module
    docstring for the exact algorithm and why it's a documented assumption
    rather than a confirmed spec.
    """
    payload = {
        "agent_id": commitment.agent_id,
        "intent_type": commitment.intent_type,
        "intended_state_hash": commitment.intended_state_hash,
        "nonce": commitment.nonce,
        "timestamp": commitment.timestamp,
        # Included (as `null` when unset) even though it's not in the frozen
        # §4.2 shape -- see schemas.py's BCCCommitment.covered_entity_address
        # docstring. It MUST be signed over, not just carried alongside the
        # signed fields: if it weren't, an attacker who intercepts an
        # otherwise-valid signed commitment could swap in a different
        # covered_entity_address without invalidating the signature, and
        # get an unrelated hospital's BAA status used to authorize access
        # against a hospital the agent never agreed to.
        "covered_entity_address": commitment.covered_entity_address,
        # Public-safe rationale used by AOS policy; signed so the policy gate
        # receives the same declared intent the signer committed to.
        "intent_rationale": commitment.intent_rationale,
        # Also signed: the self-certifying public key (see schemas.py). Signing
        # it means an attacker can't swap in a different (but validly-hashing?
        # — no: sha256 makes that infeasible) key AND re-use the signature.
        "agent_public_key": commitment.agent_public_key,
        # Canonical intent encoding (docs/plans/2026-08-18-phase1-canonical-
        # intent-encoding-proposal.md) -- signed so a captured commitment
        # can't be replayed against a different chain/deployment by simply
        # swapping these two fields and leaving the rest (and the signature)
        # untouched.
        "chain_id": commitment.chain_id,
        "verifying_contract": commitment.verifying_contract,
    }
    if commitment.invocation_id is not None:
        payload["invocation_id"] = commitment.invocation_id
    # RFC 8785 (JCS) — the single canonical JSON standard now used across all
    # components (integrity-sdk, integrity-cli, integrity-oracle, and this
    # middleware). Replaces the previous json.dumps(ensure_ascii=True) approach
    # which diverged from the Rust oracle on floats and non-ASCII content.
    import jcs
    return jcs.canonicalize(payload)


def public_key_from_commitment(
    commitment: BCCCommitment,
    subject_authorize_pubkeys: set[bytes] | None = None,
) -> Ed25519PublicKey | _BoundSuiteVerifier:
    """
    Decode the agent's carried `agent_public_key` (multibase) across all
    registered Integrity cryptographic suites AND verify it is the exact key
    the DID commits to (`compute_did_fingerprint == agent_id` suffix).

    Subject DIDs (`did:integrity:agent:<base32>`) commit to no single key:
    identity is the subject document's key set, so the binding check is
    replaced by membership — the carried key must be a currently-valid
    AUTHORIZE-role key from the subject document resolved by the caller
    (`subject_authorize_pubkeys`, raw key bytes). Without that resolution a
    subject commitment always fails closed here.
    """
    multibase = commitment.agent_public_key
    if not multibase.startswith("z"):
        raise SignatureVerificationError("agent_public_key must be multibase base58btc ('z'-prefixed)")
    try:
        suite, key_bytes = decode_multibase_pubkey(multibase)
    except ValueError as exc:
        raise SignatureVerificationError(f"agent_public_key is invalid: {exc}") from exc

    if commitment.agent_id.startswith("did:integrity:agent:"):
        if not subject_authorize_pubkeys:
            raise SignatureVerificationError(
                "subject agent_id requires subject document key resolution "
                "(no authorize-role keys supplied); failing closed"
            )
        if key_bytes not in subject_authorize_pubkeys:
            raise SignatureVerificationError(
                "agent_public_key is not an authorize-role key of the subject document"
            )
    else:
        # The load-bearing binding: this key + suite must be the exact one agent_id commits to.
        fingerprint = commitment.agent_id.removeprefix("did:integrity:")
        expected_fp = compute_did_fingerprint(key_bytes, suite.suite_id)
        if expected_fp != fingerprint:
            raise SignatureVerificationError(
                "agent_public_key does not match agent_id: DID fingerprint mismatch "
                "(a carried key that isn't the one the DID commits to is a substitution or suite-downgrade attempt)"
            )

    if suite.suite_id == "ed25519":
        try:
            return Ed25519PublicKey.from_public_bytes(key_bytes)
        except Exception as exc:
            raise SignatureVerificationError(f"agent_public_key is not a valid Ed25519 public key: {exc}") from exc
    return _BoundSuiteVerifier(suite, key_bytes)


def verify_commitment_signature(
    commitment: BCCCommitment,
    subject_authorize_pubkeys: set[bytes] | None = None,
) -> None:
    """
    Raises SignatureVerificationError if the signature doesn't check out.
    Callers MUST treat this as a hard deny (fail closed).
    """
    public_key = public_key_from_commitment(commitment, subject_authorize_pubkeys)
    message = canonical_commitment_bytes(commitment)
    try:
        signature_bytes = bytes.fromhex(commitment.signature.removeprefix("0x"))
    except ValueError as exc:
        raise SignatureVerificationError(f"signature is not valid hex: {exc}") from exc

    try:
        public_key.verify(signature_bytes, message)
    except InvalidSignature as exc:
        raise SignatureVerificationError("signature does not match commitment fields") from exc
