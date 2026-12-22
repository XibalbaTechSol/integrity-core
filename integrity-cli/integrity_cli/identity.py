"""
Local agent identity: Ed25519 keypair generation and DID documents.

This CLI deliberately does NOT hard-depend on integrity-sdk (a sibling
package being rebuilt from scratch in parallel -- see
docs/INTERFACE_CONTRACT.md). Depending on it here would couple this
package's build to the SDK's build order/API stability while both are still
in flux. Instead this module implements the minimal identity primitives
directly: real Ed25519 keys via the `cryptography` library (never an
HMAC/pseudo-signature fallback -- INTERFACE_CONTRACT.md section 4.1 is
explicit about that), producing the exact same DID document shape the
contract specifies, so integrity-oracle can consume it unmodified whichever
package generated it.

Storage location and layout now match integrity-sdk's did.py exactly --
$INTEGRITY_DID_HOME (default ~/.integrity/did), one subdirectory per
identity name holding private_key.pem and document.json. This is a
deliberate change (tri-repo audit 2026-09-12, F2): the DID document shape
was already byte-for-byte identical between the two packages, but each
persisted it under a different root (~/.integrity-cli/identity vs
~/.integrity/did), so the SAME name/agent_id could silently end up with
TWO DIFFERENT DIDs depending on which tool touched it first -- exactly what
happened to Shield's "shield-replacement" identity. Unifying the storage
location closes that permanently: this CLI still implements its own
independent code (no import of integrity_sdk), it just agrees with the SDK
on where state lives, so nothing can diverge again. See
docs/archive/2026-09/gate1-identity-boundary-handoff-2026-09-12.md for the full
reconciliation this required for identities that had already diverged.

Key storage is intentionally simple: a PKCS8 PEM file on disk, mode 0600.
This is a developer CLI for local/dev use, not a production KMS -- don't
reuse these keys for anything that matters.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import os
import stat
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


def _default_identity_dir() -> Path:
    override = os.getenv("INTEGRITY_DID_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".integrity" / "did"


# Base directory holding one subdirectory per identity name -- mirrors
# integrity-sdk's did.py::_default_did_home(). A plain module attribute
# (not a function) so existing tests can monkeypatch it directly, same
# pattern as before this change.
IDENTITY_DIR = _default_identity_dir()


def agent_dir(name: str) -> Path:
    """Per-identity directory: IDENTITY_DIR/<name>/, matching integrity-sdk's
    did.py::agent_dir nested layout exactly (private_key.pem, document.json,
    and any other per-identity file colocated the same way)."""
    return IDENTITY_DIR / name

# Multicodec varint prefix for "ed25519-pub" (0xed, 0x01), per the
# multiformats table used by the did:key method / Ed25519VerificationKey2020.
# Prepending this is what makes the multibase string self-describing as an
# Ed25519 public key rather than opaque bytes -- a verifier can look at the
# prefix alone to know how to interpret what follows.
_ED25519_MULTICODEC_PREFIX = bytes([0xED, 0x01])

_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _base58btc_encode(data: bytes) -> str:
    """Encode bytes as base58 (Bitcoin alphabet).

    Implemented locally rather than adding a dependency for something this
    small; matches the `base58` PyPI package's b58encode byte-for-byte
    (verified against the standard "hello world" test vector in
    tests/test_identity.py).
    """
    n = int.from_bytes(data, "big")
    encoded = ""
    while n > 0:
        n, rem = divmod(n, 58)
        encoded = _BASE58_ALPHABET[rem] + encoded
    # Leading zero bytes don't affect the big-endian integer value at all,
    # so they must be re-added as leading '1' characters (base58's zero digit).
    n_leading_zeros = len(data) - len(data.lstrip(b"\x00"))
    return "1" * n_leading_zeros + encoded


def _multibase_encode_pubkey(public_bytes: bytes) -> str:
    """multibase 'z' prefix (declares "base58btc") over the multicodec-tagged
    public key -- this is `publicKeyMultibase` in INTERFACE_CONTRACT.md
    section 4.1, and the standard did:key encoding."""
    return "z" + _base58btc_encode(_ED25519_MULTICODEC_PREFIX + public_bytes)


def _fingerprint(public_bytes: bytes) -> str:
    """`did:integrity:<hex-pubkey-fingerprint>` = full sha256(pubkey), 64 hex chars.

    Must be the FULL sha256 digest, not a truncation: bcc_middleware's
    reconciled signature verification (app/canonical.py::public_key_from_commitment)
    binds the carried `agent_public_key` to the DID by checking
    `sha256(pubkey).hexdigest() == fingerprint`. A 20-byte-truncated fingerprint
    (as an earlier version of this file used) could never match that full
    digest, so a CLI-built commitment would fail verification at the middleware.
    This now matches integrity-sdk's did.py::fingerprint_for_pubkey exactly.
    """
    return hashlib.sha256(public_bytes).hexdigest()


def _key_path(name: str) -> Path:
    return agent_dir(name) / "private_key.pem"


def document_path(name: str) -> Path:
    """Public so main.py can persist/read the DID document alongside the key,
    at the same path integrity-sdk's registration.py writes/reads."""
    return agent_dir(name) / "document.json"


def identity_exists(name: str = "default") -> bool:
    return _key_path(name).exists()


def generate_identity(
    name: str = "default",
    force: bool = False,
    suite: str = "ed25519",
    *,
    harness: str | None = None,
    display_name: str | None = None,
) -> dict:
# SLIP-0010 (Ed25519) derivation. Ed25519 has no public-key derivation, so
# every path segment must be hardened; that is the standard, not a shortcut.
ED25519_DERIVATION_PATH = "m/44'/0'/0'/0'"


def mnemonic_seed(mnemonic: str, passphrase: str = "") -> bytes:
    """BIP39 seed for a mnemonic: PBKDF2-HMAC-SHA512, 2048 rounds."""
    return hashlib.pbkdf2_hmac(
        "sha512", mnemonic.encode("utf-8"), b"mnemonic" + passphrase.encode("utf-8"), 2048, dklen=64
    )


def derive_ed25519_seed(seed: bytes, path: str = ED25519_DERIVATION_PATH) -> bytes:
    """SLIP-0010 Ed25519 private key at `path` (hardened segments only)."""
    digest = hmac.new(b"ed25519 seed", seed, hashlib.sha512).digest()
    key, chain = digest[:32], digest[32:]
    for segment in [s for s in path.split("/")[1:] if s]:
        if not segment.endswith("'"):
            raise ValueError("SLIP-0010 Ed25519 only supports hardened derivation (segment must end in ')")
        index = int(segment[:-1]) + 0x80000000
        digest = hmac.new(chain, b"\x00" + key + index.to_bytes(4, "big"), hashlib.sha512).digest()
        key, chain = digest[:32], digest[32:]
    return key


def persist_keypair(
    name: str,
    keypair,
    *,
    force: bool = False,
    harness: str | None = None,
    display_name: str | None = None,
) -> dict:
    """Write `keypair` as identity `name` and return its DID document.

    Kept separate from `generate_identity` so a deterministic (mnemonic-
    derived) key can be persisted with exactly the same file layout and
    permissions as a random one without changing random generation.
    """
    from integrity_sdk.did import build_did_document

    path = _key_path(name)
    if path.exists() and not force:
        raise FileExistsError(
            f"Identity '{name}' already exists at {path}. Use --force to overwrite."
        )
    agent_dir(name).mkdir(parents=True, exist_ok=True)
    path.write_bytes(keypair.private_pem())
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    doc = build_did_document(keypair.public_bytes(), suite=keypair.suite_id)
    if harness:
        doc["harness"] = harness
    if display_name:
        doc["name"] = display_name
    document_path(name).write_text(__import__("json").dumps(doc, indent=2) + "\n", encoding="utf-8")
    return doc


def generate_identity(name: str = "default", force: bool = False, suite: str = "ed25519") -> dict:
    """Generate a new keypair under `suite` (`ed25519` default, `ml-dsa-65`,
    `hybrid-ed25519-ml-dsa-65`, etc.) and persist the private key locally.

    `harness` and `display_name` are optional attribution recorded in the
    stored DID document. They are what the Oracle's registration gate reads
    (the harness an agent runs in, and the name it is shown under), so an
    operator registering a non-Claude harness does not have to hand-edit
    the document afterwards.

    Returns the DID document for the new identity. Raises FileExistsError if
    an identity with this name already exists and force=False.
    """
    from integrity_sdk.did import Keypair, build_did_document

    path = _key_path(name)
    if path.exists() and not force:
        raise FileExistsError(
            f"Identity '{name}' already exists at {path}. Use --force to overwrite."
        )
    agent_dir(name).mkdir(parents=True, exist_ok=True)
    keypair = Keypair.generate(suite=suite)
    path.write_bytes(keypair.private_pem())
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    doc = build_did_document(keypair.public_bytes(), suite=keypair.suite_id)
    if harness:
        doc["harness"] = harness
    if display_name:
        doc["name"] = display_name
    document_path(name).write_text(__import__("json").dumps(doc, indent=2) + "\n", encoding="utf-8")
    return doc


def load_keypair(name: str = "default"):
    """Load a `Keypair` for `name` across any registered Integrity cryptographic suite."""
    from integrity_sdk.did import Keypair

    path = _key_path(name)
    if not path.exists():
        raise FileNotFoundError(
            f"No identity named '{name}' found at {path}. "
            "Run `integrity identity new` first."
        )
    return Keypair.from_pem(path.read_bytes())


def load_private_key(name: str = "default") -> Ed25519PrivateKey:
    path = _key_path(name)
    if not path.exists():
        raise FileNotFoundError(
            f"No identity named '{name}' found at {path}. "
            "Run `integrity identity new` first."
        )
    pem = path.read_bytes()
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError(f"Key at {path} is not an Ed25519 key.")
    return key


def did_document_for_key(public_key: Ed25519PublicKey) -> dict:
    """Build the DID document shape pinned in INTERFACE_CONTRACT.md section
    4.1 for a given Ed25519 public key."""
    public_bytes = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    fingerprint = _fingerprint(public_bytes)
    did = f"did:integrity:{fingerprint}"
    return {
        "id": did,
        "controller": did,
        "created": datetime.datetime.now(datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z"),
        "verificationMethod": [
            {
                "id": f"{did}#key-1",
                "type": "Ed25519VerificationKey2020",
                "publicKeyMultibase": _multibase_encode_pubkey(public_bytes),
            }
        ],
    }


def _stored_document(name: str) -> dict:
    """The DID document persisted at `identity new` time, or {} if unreadable.

    Only attribution fields are reused from it; the cryptographic material is
    always rebuilt from the private key, so a stale stored copy can never
    change the DID or its verification methods.
    """
    try:
        import json

        data = json.loads(document_path(name).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def did_document(
    name: str = "default",
    *,
    harness: str | None = None,
    display_name: str | None = None,
) -> dict:
    """Load a local identity and return its DID document (supports all registered suites).

    Attribution stored by `identity new` (`harness`, `name`) is carried over,
    and explicit arguments win over it. This is the document sent to the
    Oracle by `register`, so the agent's harness and display name reach the
    registration gate instead of being dropped at the CLI boundary.
    """
    from integrity_sdk.did import build_did_document

    kp = load_keypair(name)
    doc = build_did_document(kp.public_bytes(), suite=kp.suite_id)
    stored = _stored_document(name)
    stored_harness = stored.get("harness")
    stored_name = stored.get("name")
    if harness or stored_harness:
        doc["harness"] = harness or stored_harness
    if display_name or stored_name:
        doc["name"] = display_name or stored_name
    return doc


def attach_evm_account(doc: dict, evm_address: str, chain_id: int) -> dict:
    """
    Adds a CAIP-10 `blockchainAccountId` verification method to a DID
    document, binding the off-chain Ed25519 identity to the agent's own
    on-chain EVM wallet (see wallet.py -- a deliberately separate keypair,
    not a re-derivation). Mirrors integrity-sdk's did.py::attach_evm_account
    byte-for-byte (same verification method shape), so a DID document
    produced by either package is interchangeable for any consumer
    (integrity-oracle in particular).

    Uses the `EcdsaSecp256k1RecoveryMethod2020` verification method type and
    a CAIP-10 (`eip155:<chainId>:<address>`) `blockchainAccountId`, per the
    W3C DID spec's documented pattern for binding a blockchain account to a
    DID.

    Mutates and returns `doc` rather than the more surprising "return a new
    dict" -- callers already hold a reference to the document they're
    building up (see main.py's `agent register`), and this mirrors how
    `did_document_for_key` itself is the one place that constructs the base
    shape.
    """
    key_id = f"{doc['id']}#evm-1"
    method = {
        "id": key_id,
        "type": "EcdsaSecp256k1RecoveryMethod2020",
        "controller": doc["id"],
        "blockchainAccountId": f"eip155:{chain_id}:{evm_address}",
    }
    # Idempotent: re-attaching (e.g. re-registration, or correcting the
    # chain id from a local-dev 31337 binding to Base Sepolia 84532)
    # replaces any existing #evm-1 entry instead of appending duplicates
    # with the same id. Live Oracle data had one agent with seven copies.
    methods = [
        vm
        for vm in doc.setdefault("verificationMethod", [])
        if not (isinstance(vm, dict) and vm.get("id") == key_id)
    ]
    methods.append(method)
    doc["verificationMethod"] = methods
    return doc
