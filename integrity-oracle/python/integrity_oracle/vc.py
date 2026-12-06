"""W3C Verifiable Credential issuance (`AgentIntegrityCredential`, port of `vc.rs`)."""

from __future__ import annotations

import base64
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import base58
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from integrity_oracle.crypto import canonical_json_bytes

_DEV_ISSUER_SEED_HEX = "9d61b19deffdc4a4c1a2a2a2b8b8b8b8c3c3c3c3d4d4d4d4e5e5e5e5f6f6f6f60"[:64]


def issuer_signing_key() -> Ed25519PrivateKey:
    configured = (os.environ.get("VC_ISSUER_SEED") or "").strip()
    if not configured:
        seed_file = os.environ.get("VC_ISSUER_SEED_FILE")
        if seed_file and Path(seed_file).is_file():
            configured = Path(seed_file).read_text(encoding="utf-8").strip()
    if not configured:
        allow_fixture = (os.environ.get("VC_ALLOW_DEVELOPMENT_ISSUER") or "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        if allow_fixture:
            configured = _DEV_ISSUER_SEED_HEX
    if not configured:
        raise RuntimeError(
            "VC issuer key is not configured; set VC_ISSUER_SEED or VC_ISSUER_SEED_FILE"
        )
    hex_str = configured.removeprefix("0x")
    try:
        seed = bytes.fromhex(hex_str)
    except ValueError as exc:
        raise ValueError("VC issuer seed must be 32-byte hexadecimal") from exc
    if len(seed) != 32:
        raise ValueError("VC issuer seed must be exactly 32 bytes")
    return Ed25519PrivateKey.from_private_bytes(seed)


def _did_key(vk_bytes: bytes) -> str:
    return "did:key:z" + base58.b58encode(b"\xed\x01" + vk_bytes).decode("ascii")


def trust_level(ais: int) -> str:
    if ais >= 900:
        return "AAA"
    if ais >= 800:
        return "AA"
    if ais >= 700:
        return "A"
    if ais >= 500:
        return "BBB"
    return "B"


def issue_vc(subject_did: str, ais: int, verification_tier: int) -> dict[str, Any]:
    """Build and Ed25519-sign an `AgentIntegrityCredential` for `subject_did`."""
    sk = issuer_signing_key()
    vk_bytes = sk.public_key().public_bytes_raw()
    issuer = _did_key(vk_bytes)
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    vc: dict[str, Any] = {
        "@context": [
            "https://www.w3.org/2018/credentials/v1",
            "https://xibalba.solutions/contexts/agent-trust/v1",
        ],
        "id": f"urn:uuid:{uuid.uuid4()}",
        "type": ["VerifiableCredential", "AgentIntegrityCredential"],
        "issuer": issuer,
        "issuanceDate": now,
        "credentialSubject": {
            "id": subject_did,
            "ais_score": ais,
            "verification_tier": verification_tier,
            "trust_level": trust_level(ais),
        },
    }

    canonical = canonical_json_bytes(vc)
    sig = sk.sign(canonical)
    jws = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")

    key_fragment = issuer.rsplit(":", 1)[-1] if ":" in issuer else "key-1"
    vc["proof"] = {
        "type": "Ed25519Signature2020",
        "created": now,
        "verificationMethod": f"{issuer}#{key_fragment}",
        "proofPurpose": "assertionMethod",
        "jws": jws,
    }
    return vc
