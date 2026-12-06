"""OpenZeppelin-compatible sorted-pair keccak256 Merkle tree (port of `merkle.rs`)."""

from __future__ import annotations

import struct

from Crypto.Hash import keccak


def keccak256(data: bytes) -> bytes:
    """Raw 32-byte keccak256 (Ethereum / Solidity convention, NOT NIST SHA3-256)."""
    k = keccak.new(digest_bits=256)
    k.update(data)
    return k.digest()


def hash_pair(a: bytes, b: bytes) -> bytes:
    """OpenZeppelin `MerkleProof` sorted-pair parent hash: `keccak256(min(a,b) || max(a,b))`."""
    lo, hi = (a, b) if a <= b else (b, a)
    return keccak256(lo + hi)


def telemetry_leaf_data(agent_id: str, nonce: int, payload_hash: bytes) -> bytes:
    """`abi.encodePacked(bytes(agent_id), uint64(nonce), bytes32(payload_hash))`."""
    if len(payload_hash) != 32:
        raise ValueError(f"payload_hash must be 32 bytes, got {len(payload_hash)}")
    return agent_id.encode("utf-8") + struct.pack(">Q", nonce) + payload_hash


class MerkleTree:
    """Binary Merkle tree over a fixed, ordered list of 32-byte leaf hashes."""

    def __init__(self, leaves: list[bytes]) -> None:
        if not leaves:
            raise ValueError("MerkleTree requires at least one leaf")
        levels: list[list[bytes]] = [list(leaves)]
        while len(levels[-1]) > 1:
            current = levels[-1]
            nxt: list[bytes] = []
            for i in range(0, len(current), 2):
                left = current[i]
                right = current[i + 1] if i + 1 < len(current) else current[i]
                nxt.append(hash_pair(left, right))
            levels.append(nxt)
        self._levels = levels

    def root(self) -> bytes:
        return self._levels[-1][0]

    def leaf_count(self) -> int:
        return len(self._levels[0])

    def get_proof(self, index: int) -> list[bytes] | None:
        if index < 0 or index >= len(self._levels[0]):
            return None
        proof: list[bytes] = []
        idx = index
        for level in self._levels[:-1]:
            sibling_idx = idx + 1 if idx % 2 == 0 else idx - 1
            sibling = level[sibling_idx] if sibling_idx < len(level) else level[idx]
            proof.append(sibling)
            idx //= 2
        return proof


def verify_proof(leaf: bytes, proof: list[bytes], root: bytes) -> bool:
    """Verify an inclusion proof matching OpenZeppelin `MerkleProof.verify`."""
    acc = leaf
    for sibling in proof:
        acc = hash_pair(acc, sibling)
    return acc == root
