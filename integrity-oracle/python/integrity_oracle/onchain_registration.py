"""Registration v3 on-chain EIP-712 attestation path (port of `onchain_registration.rs`)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_account.signers.local import LocalAccount
from eth_utils import to_checksum_address

from integrity_oracle.crypto.ed25519 import Ed25519Error, verify_ed25519_signature
from integrity_oracle.merkle import keccak256
from integrity_oracle.offchain_registration import DID_PREFIX

PROOF_KIND_ATTESTATION: int = 1
EIP712_NAME: str = "IntegrityAgentRegistry"
EIP712_VERSION: str = "1"


@dataclass(frozen=True)
class RegisterFields:
    pubkey: bytes  # 32 bytes
    guardian: str  # 0x-hex address
    actor: str  # 0x-hex address
    domain_id: bytes  # 32 bytes
    uri: str
    deadline: int


class AttestError(ValueError):
    """Base error for on-chain registration attestation verification."""


class MalformedSignatureError(AttestError):
    def __init__(self) -> None:
        super().__init__("signature is malformed")


class BadSignatureError(AttestError):
    def __init__(self) -> None:
        super().__init__("signature does not verify against the DID's registered ed25519 key")


def register_digest(chain_id: int, registry_address: str, fields: RegisterFields) -> bytes:
    """Compute the 32-byte EIP-712 `RegisterAgent` digest matching `AgentRegistry.registerDigest`."""
    domain = {
        "name": EIP712_NAME,
        "version": EIP712_VERSION,
        "chainId": chain_id,
        "verifyingContract": to_checksum_address(registry_address),
    }
    types = {
        "RegisterAgent": [
            {"name": "pubkey", "type": "bytes32"},
            {"name": "guardian", "type": "address"},
            {"name": "actor", "type": "address"},
            {"name": "domainId", "type": "bytes32"},
            {"name": "uriHash", "type": "bytes32"},
            {"name": "deadline", "type": "uint256"},
        ]
    }
    message = {
        "pubkey": fields.pubkey,
        "guardian": to_checksum_address(fields.guardian),
        "actor": to_checksum_address(fields.actor),
        "domainId": fields.domain_id,
        "uriHash": keccak256(fields.uri.encode("utf-8")),
        "deadline": fields.deadline,
    }
    signable = encode_typed_data(domain_data=domain, message_types=types, message_data=message)
    return keccak256(b"\x19\x01" + signable.header + signable.body)


def verify_agent_signature(pubkey: bytes, digest: bytes, signature_hex: str) -> None:
    try:
        ok = verify_ed25519_signature(digest, signature_hex, pubkey.hex())
    except Ed25519Error as exc:
        raise MalformedSignatureError() from exc
    if not ok:
        raise BadSignatureError()


def attest(attester: LocalAccount, digest: bytes) -> bytes:
    """Sign raw 32-byte EIP-712 `digest` with `attester` returning 65-byte `r || s || v` (`v` in {27,28})."""
    signed = Account.unsafe_sign_hash(digest, attester.key)
    return bytes(signed.signature)


def fingerprint_of_did(did: str) -> bytes | None:
    if not did.startswith(DID_PREFIX):
        return None
    hex_part = did[len(DID_PREFIX) :]
    if len(hex_part) != 64 or not all(c in "0123456789abcdef" for c in hex_part):
        return None
    return bytes.fromhex(hex_part)


def pubkey_matches_fingerprint(pubkey: bytes, fingerprint: bytes) -> bool:
    return hashlib.sha256(pubkey).digest() == fingerprint


def settlement_eligible(retired_at: int | None, actor: str | None) -> bool:
    return retired_at is None and actor is not None
