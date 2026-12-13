"""
Behavioral Commitment Chain (BCC) commitment construction — docs/INTERFACE_CONTRACT.md §4.2.

A BCC commitment is the intent-lock object an agent produces *before* taking
an action: "I, agent X, am about to do intent Y, whose payload hashes to Z,
and I've signed this whole statement with my DID key." `bcc_middleware`
(a sibling package, built independently and in parallel) receives this exact
JSON shape at `POST /v1/bcc/intercept` and must be able to reconstruct the
same hash and verify the same signature from the raw JSON alone — so the
canonicalization rules below are not a style preference, they're part of the
wire protocol.

Canonical JSON encoding (used for BOTH the intent-payload hash and the
commitment signature):
  - RFC 8785 (JSON Canonicalization Scheme / JCS), implemented via the `jcs`
    Python library and the `serde_jcs` Rust crate. All components (integrity-sdk,
    integrity-cli, bcc_middleware, and integrity-oracle) now use the same standard.
  - JCS mandates: keys sorted lexicographically (UTF-16 code unit order),
    no inserted whitespace, ECMAScript `Number::toString` for floats, and
    raw UTF-8 passthrough for non-ASCII characters.
  - This replaces the previous `json.dumps(sort_keys=True, ensure_ascii=True)`
    approach, which diverged from the Rust oracle on float representation
    (~20% signature rejection) and non-ASCII escaping.
  - Integers only for `nonce` and `timestamp` — never floats.

Hash function: intended_state_hash is fixed by the contract to be SHA-256
of the canonical intent payload (not a policy choice made here).
"""

from __future__ import annotations

import hashlib
import json
import fcntl
import os
import threading
import time
import uuid
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from .did import Keypair, public_key_multibase, verify_signature
from .core.jcs import canonical_bytes as _core_canonical_bytes


def canonical_json_bytes(obj: Any) -> bytes:
    """The one and only canonicalization used across the SDK for anything
    that gets hashed or signed: RFC 8785 JCS, implemented once in
    `integrity_sdk.core.jcs` (SDK contract C1). Kept under this name because
    the BCC wire format and its callers already use it."""
    return _core_canonical_bytes(obj)


def hash_intent_payload(intent_payload: Dict[str, Any]) -> str:
    """SHA-256 of the canonical intent payload, as `0x`-prefixed hex —
    this becomes `intended_state_hash` (§4.2)."""
    digest = hashlib.sha256(canonical_json_bytes(intent_payload)).hexdigest()
    return "0x" + digest


def new_invocation_id() -> str:
    """Return a canonical, globally unique identifier for one attempted action."""
    return str(uuid.uuid4())


class NonceStore:
    """
    Persists a monotonically increasing per-agent nonce to disk so it
    survives process restarts. §4.2 requires the BCC `nonce` to be
    "monotonic per-agent" — a nonce that resets to 0 on every restart would
    let a compromised or buggy client replay an old commitment's nonce,
    which is exactly what monotonicity is meant to prevent.

    The counter is protected by a separate advisory lock file so independent
    hook processes sharing one agent identity cannot allocate the same nonce.
    Writes use replace + fsync so a crash cannot leave a truncated counter.
    """

    def __init__(self, path: Path):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._lock_path = self._path.with_name(self._path.name + ".lock")

    def next(self) -> int:
        with self._lock:
            with self._lock_path.open("a+") as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                current = 0
                if self._path.exists():
                    raw = self._path.read_text().strip()
                    try:
                        current = int(raw)
                    except ValueError as exc:
                        raise RuntimeError(
                            f"BCC nonce file is invalid; refusing to reset it: {self._path}"
                        ) from exc
                    if current < 0:
                        raise RuntimeError(
                            f"BCC nonce file is negative; refusing to reset it: {self._path}"
                        )
                # Millisecond epoch time provides a recovery floor when an
                # earlier client version lost increments to concurrent
                # read/modify/write races. Keep incrementing from the saved
                # value within the same millisecond and never move backward.
                nxt = max(current + 1, time.time_ns() // 1_000_000)
                fd, temp_name = tempfile.mkstemp(
                    prefix=f".{self._path.name}.", dir=self._path.parent
                )
                try:
                    with os.fdopen(fd, "w") as temp_file:
                        temp_file.write(str(nxt))
                        temp_file.flush()
                        os.fsync(temp_file.fileno())
                    os.replace(temp_name, self._path)
                    dir_fd = os.open(self._path.parent, os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                finally:
                    if os.path.exists(temp_name):
                        os.unlink(temp_name)
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                return nxt


def build_bcc_commitment(
    *,
    agent_id: str,
    intent_type: str,
    intent_payload: Dict[str, Any],
    nonce: int,
    keypair: Keypair,
    chain_id: int,
    verifying_contract: str,
    timestamp_ms: Optional[int] = None,
    covered_entity_address: Optional[str] = None,
    token_count: Optional[int] = None,
    trace_id: Optional[str] = None,
    span_id: Optional[str] = None,
    intent_rationale: Optional[str] = None,
    agent_thought: Optional[str] = None,
    invocation_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Construct and sign a BCC commitment (§4.2, plus the reconciled
    extension fields below):

        {agent_id, intent_type, intended_state_hash, nonce, timestamp,
         covered_entity_address, agent_public_key, chain_id,
         verifying_contract, signature}

    Field names are load-bearing (per the contract) — do not rename them.

    Fields beyond the frozen §4.2 five are signed over here, and MUST
    match `bcc_middleware/app/canonical.py` byte-for-byte or every signature
    fails verification:

      - `covered_entity_address`: the hospital an `EMR_WRITE`/clinical intent
        is against (nullable for non-healthcare intents). Signed, not just
        carried, so an attacker can't swap the target hospital on an
        otherwise-valid commitment (see schemas.py's field docstring).

      - `agent_public_key`: the agent's Ed25519 public key in the same
        multibase form as the DID document's `publicKeyMultibase` (§4.1).
        This is REQUIRED because this SDK's DID fingerprint is
        `sha256(pubkey)`, NOT the raw pubkey — so a verifier holding only the
        `agent_id` DID string cannot recover the key to check the signature.
        Carrying it here makes the commitment self-verifying: the middleware
        confirms `sha256(decoded_pubkey) == did_fingerprint` (binding the key
        to the DID, so it can't be substituted) and then verifies the
        signature against it. No external DID-resolution round-trip needed.

      - `chain_id` / `verifying_contract`: REQUIRED (docs/plans/2026-08-18-
        phase1-canonical-intent-encoding-proposal.md). Without these, a
        commitment signed once was valid, byte-for-byte, against any chain or
        any deployment of the protocol sharing the signing agent's DID.
        `chain_id` is the EVM chain ID this commitment is scoped to;
        `verifying_contract` is the `XibalbaAgentRegistry` address for that
        chain — the one address every downstream primitive in this
        architecture already resolves through. `bcc_middleware` denies a
        commitment whose `chain_id` doesn't match its own configured chain;
        it denies on a `verifying_contract` mismatch only when it has a
        configured registry address (see `bcc_middleware/app/main.py`'s
        deployment-binding check for why that second check is conditional,
        not unconditional, as a disclosed limitation rather than a silent
        downgrade).
    """
    timestamp_ms = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
    intended_state_hash = hash_intent_payload(intent_payload)

    # Resolve the AOS context BEFORE signing. `intent_rationale` is the
    # canonical signed field (bcc_middleware/app/canonical.py) and the one
    # policy prefers; `agent_thought` is only a legacy alias for it. A thought
    # that exists only in the active AOS span context must therefore land in
    # `intent_rationale` before the signature is computed -- applying it after
    # signing, to the alias alone, left the signed field null while the
    # middleware schema normalized the alias into it, so verification ran over
    # bytes the signer never signed. Explicit arguments win over the ambient
    # context; telemetry stays best-effort and never blocks signing.
    try:
        from .telemetry.aos_span import get_current_aos_context

        aos_ctx = get_current_aos_context()
    except Exception:
        aos_ctx = {}

    rationale = (
        intent_rationale
        or agent_thought
        or aos_ctx.get("intent_rationale")
        or aos_ctx.get("agent_thought")
    )
    resolved_trace_id = trace_id or aos_ctx.get("trace_id")
    resolved_span_id = span_id or aos_ctx.get("span_id")

    # The object that gets signed is the commitment MINUS the signature
    # field itself (you can't sign your own signature). Both sender and
    # receiver must derive this exact dict shape from the final JSON by just
    # dropping `signature` — no other field is excluded.
    unsigned = {
        "agent_id": agent_id,
        "intent_type": intent_type,
        "intended_state_hash": intended_state_hash,
        "nonce": nonce,
        "timestamp": timestamp_ms,
        "covered_entity_address": covered_entity_address,
        "agent_public_key": (
            keypair.public_key_multibase()
            if hasattr(keypair, "public_key_multibase")
            else public_key_multibase(keypair.public_bytes())
        ),
        "intent_rationale": rationale,
        "chain_id": chain_id,
        "verifying_contract": verifying_contract,
    }
    if invocation_id is not None:
        # Additive v1 extension: present values are signed; absence preserves verification
        # compatibility for commitments produced before invocation correlation existed.
        parsed_invocation_id = uuid.UUID(invocation_id)
        canonical_invocation_id = str(parsed_invocation_id)
        if invocation_id != canonical_invocation_id or parsed_invocation_id.int == 0:
            raise ValueError("invocation_id must be a non-nil lowercase canonical UUID")
        unsigned["invocation_id"] = canonical_invocation_id
    signature_bytes = keypair.sign(canonical_json_bytes(unsigned))

    commitment = dict(unsigned)
    commitment["signature"] = "0x" + signature_bytes.hex()

    # --- AOS observability metadata (post-signing, not part of the signed payload) ---
    # trace_id/span_id are carried for bcc_middleware's OPA AOS gate and audit
    # trail under their canonical names, resolved above (explicit argument
    # first, then the active AOS span context). `agent_thought` is retained
    # only as an equal-valued backward-compat alias of the signed
    # `intent_rationale` -- never a second, divergent copy of the thought.
    commitment["trace_id"] = resolved_trace_id
    commitment["span_id"] = resolved_span_id
    commitment["agent_thought"] = rationale
    commitment["token_count"] = token_count
    return commitment


def verify_bcc_commitment(
    commitment: Dict[str, Any],
    pubkey_bytes: bytes | None = None,
    *,
    suite: str = "ed25519",
) -> bool:
    """
    Independently re-derive the signed payload from `commitment` and check
    its signature. Supports both explicit `pubkey_bytes` (with `suite`) and
    automatic multibase suite/key recovery from `commitment["agent_public_key"]`.
    """
    sig_hex = commitment.get("signature", "")
    if not sig_hex.startswith("0x"):
        return False
    try:
        signature_bytes = bytes.fromhex(sig_hex[2:])
    except ValueError:
        return False

    _POST_SIGNING_FIELDS = {"signature", "trace_id", "span_id", "agent_thought", "token_count"}
    unsigned = {k: v for k, v in commitment.items() if k not in _POST_SIGNING_FIELDS}
    message = canonical_json_bytes(unsigned)
    if pubkey_bytes is None:
        from .crypto.suites import verify_with_multibase

        multibase = commitment.get("agent_public_key", "")
        return verify_with_multibase(multibase, message, signature_bytes)
    # If `agent_public_key` carries a non-Ed25519 multicodec suite and caller left default suite,
    # auto-detect from multibase while confirming `pubkey_bytes` matches!
    multibase = commitment.get("agent_public_key")
    if isinstance(multibase, str) and multibase.startswith("z") and suite == "ed25519":
        from .crypto.suites import decode_multibase_pubkey

        try:
            detected_suite, decoded_pk = decode_multibase_pubkey(multibase)
            if decoded_pk == pubkey_bytes:
                return detected_suite.verify(pubkey_bytes, message, signature_bytes)
        except ValueError:
            pass
    return verify_signature(pubkey_bytes, message, signature_bytes, suite=suite)

def submit_commitment(commitment: Dict[str, Any], bcc_middleware_url: str) -> Dict[str, Any]:
    """
    Submits a signed BCC commitment to bcc_middleware's pre-execution gate and
    auto-tags the operation with OTel spans for the Fidelity vector (BCC resolution status).
    """
    import requests
    from .telemetry.core import get_tracer
    from .transport_security import validate_endpoint_url

    bcc_middleware_url = validate_endpoint_url(
        bcc_middleware_url.rstrip("/"), name="bcc_middleware_url"
    )
    from .telemetry.conventions import EconomicAttributes

    tracer = get_tracer("integrity_sdk.bcc")
    with tracer.start_as_current_span("integrity.bcc.intercept") as span:
        intent_hash = commitment.get("intended_state_hash", "")
        if intent_hash:
            span.set_attribute(EconomicAttributes.BCC_INTENT_HASH, intent_hash)
            
        try:
            resp = requests.post(f"{bcc_middleware_url}/v1/bcc/intercept", json=commitment, timeout=10)
            resp.raise_for_status()
            result = resp.json()
            
            authorized = result.get("authorized", False)
            status = "authorized" if authorized else "denied"
            span.set_attribute(EconomicAttributes.BCC_RESOLUTION_STATUS, status)
            if not authorized:
                span.set_attribute("integrity.bcc.denial_reason", result.get("reason", "unknown"))
            return result
        except Exception as e:
            span.set_attribute(EconomicAttributes.BCC_RESOLUTION_STATUS, "error")
            span.record_exception(e)
            raise
