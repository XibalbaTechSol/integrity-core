"""Modular multibase signature helpers shared by packs, receipts and checkpoints.

Signer identities are multibase public keys (`z` + base58btc of the
multicodec-tagged public key across registered suites: Ed25519, Ed448, NIST FIPS
204 ML-DSA-44/65/87, and composite `hybrid-ed25519-ml-dsa-65`), the same form
DID documents use, so a key can be compared, pinned in configuration and
verified without out-of-band algorithm hints or downgrade risk.
"""

from __future__ import annotations

from typing import Collection, Tuple

from ..crypto.suites import SignatureSuite, decode_multibase_pubkey, verify_with_multibase


def decode_signer_multibase(value: str) -> Tuple[SignatureSuite, bytes]:
    """Decode a multibase public key into `(suite, raw_pubkey_bytes)`; raises `ValueError` on malformation."""
    return decode_multibase_pubkey(value)


def public_key_from_multibase(value: str) -> bytes:
    """Decode a multibase public key into raw key bytes; raises `ValueError` when malformed."""
    _, raw_key = decode_multibase_pubkey(value)
    return raw_key


def signer_matches(signer_key: str, trusted: Collection[str]) -> bool:
    """Whether `signer_key` is one of the trusted keys (compared as `(suite_id, raw_key_bytes)`)."""
    try:
        wanted_suite, wanted_bytes = decode_multibase_pubkey(signer_key)
    except ValueError:
        return False
    for candidate in trusted:
        try:
            cand_suite, cand_bytes = decode_multibase_pubkey(candidate)
            if cand_suite.suite_id == wanted_suite.suite_id and cand_bytes == wanted_bytes:
                return True
        except ValueError:
            continue
    return False


def verify_multibase_signature(signer_key: str, message: bytes, signature_hex: str) -> bool:
    """Verify a hex signature against a multibase public key using its encoded suite; False on any malformation."""
    if not isinstance(signature_hex, str):
        return False
    try:
        signature = bytes.fromhex(signature_hex.removeprefix("0x"))
    except (ValueError, TypeError):
        return False
    return verify_with_multibase(signer_key, message, signature)
