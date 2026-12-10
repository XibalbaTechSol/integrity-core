"""Registration v3 on-chain path (spec Part 3, proof kind 1).

Matches onchain_registration.rs.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from eth_account import Account
from eth_utils import keccak

from integrity_oracle.crypto.ed25519 import verify_ed25519_signature

PROOF_KIND_ATTESTATION = 1
EIP712_NAME = "IntegrityAgentRegistry"
EIP712_VERSION = "1"
DID_PREFIX = "did:integrity:"

EIP712_DOMAIN_TYPEHASH = keccak(
    text="EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
)
REGISTER_AGENT_TYPEHASH = keccak(
    text="RegisterAgent(bytes32 pubkey,address guardian,address actor,bytes32 domainId,bytes32 uriHash,uint256 deadline)"
)


class AttestError(Exception):
    """On-chain attestation error."""


class MalformedSignatureError(AttestError):
    pass


class BadSignatureError(AttestError):
    pass


@dataclass
class RegisterFields:
    pubkey: bytes  # 32 bytes
    guardian: str  # 0x hex address
    actor: str  # 0x hex address
    domain_id: bytes  # 32 bytes
    uri: str
    deadline: int


def _address_to_bytes32(addr: str) -> bytes:
    clean = addr.lower()
    if clean.startswith("0x"):
        clean = clean[2:]
    return bytes.fromhex(clean).rjust(32, b"\x00")


def eip712_domain_separator(chain_id: int, verifying_contract: str) -> bytes:
    """Computes EIP-712 domain separator."""
    return keccak(
        EIP712_DOMAIN_TYPEHASH
        + keccak(EIP712_NAME.encode("utf-8"))
        + keccak(EIP712_VERSION.encode("utf-8"))
        + chain_id.to_bytes(32, "big")
        + _address_to_bytes32(verifying_contract)
    )


def register_digest(chain_id: int, registry_address: str, fields: RegisterFields) -> bytes:
    """Computes EIP-712 signing digest matching AgentRegistry.registerDigest."""
    domain_sep = eip712_domain_separator(chain_id, registry_address)
    uri_hash = keccak(fields.uri.encode("utf-8"))
    struct_hash = keccak(
        REGISTER_AGENT_TYPEHASH
        + fields.pubkey
        + _address_to_bytes32(fields.guardian)
        + _address_to_bytes32(fields.actor)
        + fields.domain_id
        + uri_hash
        + fields.deadline.to_bytes(32, "big")
    )
    return keccak(b"\x19\x01" + domain_sep + struct_hash)


def verify_agent_signature(pubkey: bytes, digest: bytes, signature_hex: str) -> None:
    """Checks agent's Ed25519 signature over the raw 32-byte digest."""
    try:
        valid = verify_ed25519_signature(digest, signature_hex, pubkey.hex())
        if not valid:
            raise BadSignatureError("signature does not verify against agent's ed25519 key")
    except Exception as e:
        raise MalformedSignatureError("malformed signature") from e


def attest(attester_private_key: str | bytes, digest: bytes) -> bytes:
    """Signs digest with attester ECDSA key, returning 65-byte r || s || v signature."""
    account = Account.from_key(attester_private_key)
    sig = account.unsafe_sign_hash(digest)
    return sig.r.to_bytes(32, "big") + sig.s.to_bytes(32, "big") + sig.v.to_bytes(1, "big")


def fingerprint_of_did(did: str) -> bytes | None:
    """Extracts 32-byte fingerprint from did:integrity:<64 hex>."""
    if not did.startswith(DID_PREFIX):
        return None
    hex_part = did[len(DID_PREFIX) :]
    if len(hex_part) != 64 or not all(c in "0123456789abcdef" for c in hex_part):
        return None
    return bytes.fromhex(hex_part)


def pubkey_matches_fingerprint(pubkey: bytes, fingerprint: bytes) -> bool:
    """Verifies sha256(pubkey) == fingerprint."""
    return hashlib.sha256(pubkey).digest() == fingerprint


def settlement_eligible(retired_at: int | None, actor: str | None) -> bool:
    """Active record with a bound actor account."""
    return retired_at is None and actor is not None and actor != ""
