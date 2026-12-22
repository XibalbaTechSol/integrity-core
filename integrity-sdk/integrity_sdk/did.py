"""
Decentralized Identifier (DID) module for the Integrity Protocol.

Implements the `did:integrity:<hex-pubkey-fingerprint>` method described in
docs/INTERFACE_CONTRACT.md §4.1. Identity here is *key-based*, not
hardware-based: the DID is derived from an Ed25519 public key, and anyone
holding the matching private key can produce signatures that verify against
the DID document's `verificationMethod`. There is no hardware fallback and
no non-Ed25519 signing path — see `_REMOVED: HMAC fallback` note below for
why that matters.

Security note on the old prototype: the previous SDK (integrity-sdk v2.2.0)
shipped a `_DeterministicKeypair` that signed with HMAC-SHA512 over a seed
derived from the machine's hardware fingerprint whenever the `cryptography`
package was missing. That is NOT a signature scheme — HMAC is symmetric, so
"verifying" it requires the same secret the signer used, which defeats the
entire point of a DID (public verifiability by third parties who never see
the private key). This rebuild requires `cryptography` unconditionally: if
it isn't installed, DID creation fails loudly instead of silently downgrading
to a scheme that only *looks* like a signature.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Optional, Tuple

import base58
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives import serialization
from cryptography.exceptions import InvalidSignature

from .crypto.suites import (
    DEFAULT_SUITE_ID,
    ED25519_SUITE,
    SignatureSuite,
    compute_did_fingerprint,
    decode_multibase_pubkey,
    encode_multibase_pubkey,
    get_suite,
    load_private_key_from_pem,
    suite_for_private_key,
    verify_with_multibase,
)

import hashlib
import shutil
import tempfile

# Multicodec prefix for "ed25519-pub" (0xed, varint-encoded) followed by the
# format byte 0x01. Kept exported for backward compatibility; multi-suite
# callers should use `integrity_sdk.crypto.suites` (`encode_multibase_pubkey` /
# `decode_multibase_pubkey`), which dispatches across Ed25519, Ed448, NIST FIPS
# 204 ML-DSA-44/65/87, and composite `hybrid-ed25519-ml-dsa-65`.
_MULTICODEC_ED25519_PUB = ED25519_SUITE.multicodec_prefix

_DID_METHOD = "integrity"


class Keypair:
    """Suite-agile asymmetric keypair wrapper (`ed25519` default, plus `ed448`,
    NIST FIPS 204 `ml-dsa-44`/`ml-dsa-65`/`ml-dsa-87`, and composite
    `hybrid-ed25519-ml-dsa-65`) with the sign/verify/serialize surface the SDK needs."""

    def __init__(self, private_key: object, *, suite: SignatureSuite | None = None):
        self._suite = suite if suite is not None else suite_for_private_key(private_key)
        self._sk = private_key
        self._pk_bytes = self._suite.public_bytes_from_private(private_key)

    @property
    def suite(self) -> SignatureSuite:
        return self._suite

    @property
    def suite_id(self) -> str:
        return self._suite.suite_id

    @classmethod
    def generate(cls, suite: str = DEFAULT_SUITE_ID) -> "Keypair":
        resolved = get_suite(suite)
        return cls(resolved.generate_private_key(), suite=resolved)

    @classmethod
    def from_pem(cls, pem_bytes: bytes) -> "Keypair":
        suite, sk = load_private_key_from_pem(pem_bytes)
        return cls(sk, suite=suite)

    def sign(self, message: bytes) -> bytes:
        """Suite-native signature over `message` (64B for Ed25519, 3309B for
        ML-DSA-65, 3373B domain-separated composite for hybrid-ed25519-ml-dsa-65).
        Callers are responsible for canonicalizing `message` first (see bcc.py)."""
        return self._suite.sign(self._sk, message)

    def public_bytes(self) -> bytes:
        """Raw public key bytes for this keypair's cryptographic suite."""
        return self._pk_bytes

    def public_key_multibase(self) -> str:
        """Self-describing base58btc multibase (`z...`) with multicodec prefix."""
        return encode_multibase_pubkey(self._pk_bytes, self._suite.suite_id)

    def did_fingerprint(self) -> str:
        """64-hex SHA-256 fingerprint for `did:integrity:<fingerprint>`."""
        return compute_did_fingerprint(self._pk_bytes, self._suite.suite_id)

    def private_pem(self) -> bytes:
        return self._suite.private_to_pem(self._sk)

    def private_bytes_raw(self) -> bytes:
        """Raw seed/private bytes for internal key-derivation or equality checks."""
        return self._suite.private_bytes_raw(self._sk)


def verify_signature(
    pubkey_bytes: bytes,
    message: bytes,
    signature: bytes,
    *,
    suite: str = DEFAULT_SUITE_ID,
) -> bool:
    """Verify a raw signature against raw public key bytes under `suite`
    (defaults to `'ed25519'` for backward compatibility). Callers holding a
    self-describing multibase key should prefer `verify_with_multibase`."""
    try:
        resolved = get_suite(suite)
    except ValueError:
        return False
    return resolved.verify(pubkey_bytes, message, signature)


def fingerprint_for_pubkey(pubkey_bytes: bytes, *, suite: str = DEFAULT_SUITE_ID) -> str:
    """
    The DID's `<hex-pubkey-fingerprint>` component (64 lowercase hex chars).

    - For `ed25519`: SHA-256 over the raw 32-byte Ed25519 public key (100%
      byte-compatible with existing identities and on-chain records).
    - For non-Ed25519 suites (`ml-dsa-65`, `hybrid-ed25519-ml-dsa-65`, etc.):
      SHA-256 over `multicodec_prefix || pubkey_bytes` for strict cross-suite
      domain separation.
    """
    return compute_did_fingerprint(pubkey_bytes, suite)


def public_key_multibase(pubkey_bytes: bytes, *, suite: str = DEFAULT_SUITE_ID) -> str:
    """Multibase (base58btc, 'z' prefix) encoding of the multicodec-tagged
    public key, per §4.1 / §3.8's `publicKeyMultibase`."""
    return encode_multibase_pubkey(pubkey_bytes, suite)


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def build_did_document(pubkey_bytes: bytes, *, suite: str = DEFAULT_SUITE_ID) -> dict:
    """Build the DID document per §4.1 / §3.8. Field names and nesting are
    load-bearing for integrity-oracle."""
    resolved = get_suite(suite)
    fingerprint = compute_did_fingerprint(pubkey_bytes, resolved.suite_id)
    did = f"did:{_DID_METHOD}:{fingerprint}"
    key_id = f"{did}#key-1"
    return {
        "id": did,
        "controller": did,
        "created": _iso_now(),
        "verificationMethod": [
            {
                "id": key_id,
                "type": resolved.verification_method_type,
                "publicKeyMultibase": encode_multibase_pubkey(pubkey_bytes, resolved.suite_id),
            }
        ],
    }


def attach_evm_account(doc: dict, evm_address: str, chain_id: int) -> dict:
    """
    Adds a CAIP-10 `blockchainAccountId` verification method to a DID
    document, binding the off-chain Ed25519 identity to the agent's own
    on-chain EVM wallet (see wallet.py — a deliberately separate keypair,
    not a re-derivation).

    This directly retires bcc_middleware's `chain.py::agent_id_to_address`
    fake `keccak256(pubkey)[-20:]` derivation (flagged there as an
    "INTEGRATION FLAG" placeholder): once an agent's real DID document
    carries this real address, any consumer that used to guess an address
    from the DID fingerprint can read it here instead.

    Uses the `EcdsaSecp256k1RecoveryMethod2020` verification method type and
    a CAIP-10 (`eip155:<chainId>:<address>`) `blockchainAccountId`, per the
    W3C DID spec's documented pattern for binding a blockchain account to a
    DID (this is the same shape `did:pkh` and most EVM-aware DID resolvers
    already expect, so this stays interoperable outside this protocol too).

    Mutates and returns `doc` rather than the more surprising "return a new
    dict" — callers already hold a reference to the document they're
    building up (see registration.py), and this mirrors how
    `build_did_document` itself is the one place that constructs the base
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


# ---------------------------------------------------------------------------
# Identity layout: public DID file in the harness root, private key outside it
# ---------------------------------------------------------------------------
#
# A harness root (`$HERMES_HOME`, `$CODEX_HOME`, `$CLAUDE_CONFIG_DIR`) is the
# directory an agent harness keeps its own configuration, transcripts and
# plugins in. It is routinely synced, backed up, attached to bug reports, and
# read by the agent's own file tools -- so it is the wrong place for the key
# that *is* the agent's identity. The layout is therefore split:
#
#   <harness root>/agent.did.json          public: DID, public key, agent label
#   <key home>/profiles/<profile-id>/<agent>/private_key.pem   secret, 0600
#
# `<key home>` is `$INTEGRITY_DID_HOME` or `~/.integrity/did`. `<profile-id>`
# is a hash of the resolved harness root, so the same agent label in two
# harness profiles stays two distinct identities (the isolation the previous
# in-root layout provided) without placing key material inside either root.
#
# Earlier builds wrote keys to `<harness root>/.integrity/did/<agent>/`.
# `load_or_create_did` relocates that legacy layout on first use: it copies,
# verifies the copy derives the same DID, and only then removes the in-root
# key. It never mints a replacement key while a legacy key exists.

DID_FILE_NAME = "agent.did.json"
DID_FILE_VERSION = 1

# Harness root environment variables. No precedence order is applied between
# them: when more than one is set to a *different* directory, resolution fails
# closed, because silently preferring one (e.g. a Codex session launched from
# inside Hermes inheriting both variables) binds the wrong identity.
HARNESS_ROOT_ENV_VARS = ("HERMES_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR")

# Explicit disambiguation, checked before the harness variables.
PROFILE_ROOT_ENV_VAR = "INTEGRITY_PROFILE_ROOT"

# The pre-relocation in-root store, relative to a harness root.
_LEGACY_IN_ROOT_STORE = Path(".integrity") / "did"


class AmbiguousProfileRootError(RuntimeError):
    """More than one harness root is in effect and none was chosen explicitly."""


class KeyStoreInsideProfileRootError(RuntimeError):
    """The configured key store would place private keys inside a harness root."""


def _key_home() -> Path:
    """Root of the private key store: `$INTEGRITY_DID_HOME` or `~/.integrity/did`."""
    override = os.getenv("INTEGRITY_DID_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".integrity" / "did"


def resolve_profile_root(explicit: str | Path | None = None) -> Optional[Path]:
    """Return the harness root in effect, or None when no harness root applies.

    Order: the `explicit` argument, then `$INTEGRITY_PROFILE_ROOT`, then the
    harness variables in `HARNESS_ROOT_ENV_VARS` -- which must agree. The
    returned path is resolved (symlinks followed) so hashing and containment
    checks are stable; it is not required to exist here (callers that write a
    DID file check that separately).
    """
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    pinned = os.getenv(PROFILE_ROOT_ENV_VAR)
    if pinned:
        return Path(pinned).expanduser().resolve()
    candidates = {
        name: Path(value).expanduser().resolve()
        for name in HARNESS_ROOT_ENV_VARS
        if (value := os.getenv(name))
    }
    distinct = set(candidates.values())
    if len(distinct) > 1:
        described = ", ".join(f"{name}={path}" for name, path in sorted(candidates.items()))
        raise AmbiguousProfileRootError(
            f"more than one harness root is set ({described}); set {PROFILE_ROOT_ENV_VAR} "
            "to the one this agent belongs to"
        )
    return next(iter(distinct), None)


def profile_id(profile_root: Path) -> str:
    """Stable, non-reversible identifier for a harness root (128-bit SHA-256 prefix)."""
    return hashlib.sha256(str(Path(profile_root).resolve()).encode("utf-8")).hexdigest()[:32]


def _is_within(path: Path, root: Path) -> bool:
    resolved_path = path.expanduser().resolve()
    resolved_root = root.expanduser().resolve()
    return resolved_path == resolved_root or resolved_root in resolved_path.parents


def key_store_for_profile(profile_root: Path | None) -> Path:
    """Private key store for a harness root (or the plain key home when None).

    `$INTEGRITY_DID_HOME`, when set, is used exactly as given (an operator's
    explicit choice, as before) -- but never when it resolves inside the harness
    root, which is the layout this module exists to prevent.
    """
    if os.getenv("INTEGRITY_DID_HOME"):
        store = _key_home()
    elif profile_root is not None:
        store = _key_home() / "profiles" / profile_id(profile_root)
    else:
        store = _key_home()
    if profile_root is not None and _is_within(store, profile_root):
        raise KeyStoreInsideProfileRootError(
            f"key store {store} is inside harness root {profile_root}; private keys must live "
            "outside the harness root. Unset INTEGRITY_DID_HOME or point it elsewhere."
        )
    return store


def legacy_in_root_store(profile_root: Path) -> Path:
    """Where earlier builds kept keys inside a harness root (read only for relocation)."""
    return Path(profile_root) / _LEGACY_IN_ROOT_STORE


def _default_did_home() -> Path:
    """Key store for callers that do not name a harness root explicitly."""
    return key_store_for_profile(resolve_profile_root())


def agent_dir(agent_id: Optional[str], *, did_home_root: str | Path | None = None) -> Path:
    """Public so other modules (bcc.py's NonceStore, client.py's offline
    cache) can co-locate their own per-agent state next to the DID files
    without duplicating the path-resolution logic. Harness adapters pass the
    key store for their profile (`key_store_for_profile`); otherwise the
    default resolution in `_default_did_home` applies."""
    base = Path(did_home_root).expanduser() if did_home_root is not None else _default_did_home()
    return base / (agent_id or "default")


def did_home() -> Path:
    """Public accessor for the DID storage root (`$INTEGRITY_DID_HOME`, default
    `~/.integrity/did`, namespaced per harness root when one is in effect) --
    lets sibling modules (agent_subject.py) co-locate state alongside the
    per-agent directories without re-resolving the env vars themselves."""
    return _default_did_home()


# ---------------------------------------------------------------------------
# Public DID file (`agent.did.json` in the harness root)
# ---------------------------------------------------------------------------

# Field names that must never appear in the public DID file. Checked on write
# and on read, so a hand-edited or tampered file cannot smuggle a secret into a
# directory the harness shares.
_SECRET_FIELD_MARKERS = ("private", "secret", "seed", "password", "mnemonic", "keystore", "token")


class DidFileError(ValueError):
    """The harness DID file is malformed, inconsistent, or carries secret fields."""


def did_file_path(profile_root: Path) -> Path:
    return Path(profile_root) / DID_FILE_NAME


def _reject_secret_fields(payload: dict, path: Path) -> None:
    for key in payload:
        lowered = str(key).lower()
        if any(marker in lowered for marker in _SECRET_FIELD_MARKERS):
            raise DidFileError(f"{path} contains a secret-bearing field {key!r}; the DID file is public data only")


def _pubkey_from_multibase(value: str) -> Tuple[SignatureSuite, bytes]:
    try:
        return decode_multibase_pubkey(value)
    except ValueError as exc:
        raise DidFileError(f"public_key_multibase is invalid: {exc}") from exc


def write_did_file(
    profile_root: Path,
    *,
    did: str,
    public_key: bytes,
    agent_id: str,
    harness: str,
    profile: str | None,
    suite: str = DEFAULT_SUITE_ID,
) -> Path:
    """Write the public DID file atomically (mode 0644: it is meant to be readable).

    The file binds a harness root to one DID. It holds no key material and no
    path to the key store (the store is derived from the root, so recording it
    would only create a second source of truth that can drift).
    """
    expected = f"did:{_DID_METHOD}:{fingerprint_for_pubkey(public_key, suite=suite)}"
    if did != expected:
        raise DidFileError(f"DID {did} does not derive from the supplied public key ({expected})")
    root = Path(profile_root).resolve()
    payload = {
        "did_file_version": DID_FILE_VERSION,
        "did": did,
        "public_key_multibase": public_key_multibase(public_key, suite=suite),
        "agent_id": agent_id,
        "harness": harness,
        "profile": profile,
        "profile_root": str(root),
    }
    path = did_file_path(root)
    fd, temporary = tempfile.mkstemp(prefix=f".{DID_FILE_NAME}.", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2) + "\n")
        os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return path


def read_did_file(profile_root: Path) -> Optional[dict]:
    """Read and validate the DID file, or return None when the root has none.

    Validation: known version, no secret-bearing fields, the DID derives from
    the recorded public key, and the recorded root is this root (a copied
    harness directory must not silently reuse another root's identity).
    """
    root = Path(profile_root).resolve()
    path = did_file_path(root)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DidFileError(f"invalid DID file at {path}") from exc
    if not isinstance(payload, dict) or payload.get("did_file_version") != DID_FILE_VERSION:
        raise DidFileError(f"unsupported DID file at {path}")
    _reject_secret_fields(payload, path)
    for field in ("did", "agent_id", "public_key_multibase"):
        if not isinstance(payload.get(field), str):
            raise DidFileError(f"DID file at {path} is missing {field!r}")
    decoded_suite, public_key = _pubkey_from_multibase(payload["public_key_multibase"])
    if payload["did"] != f"did:{_DID_METHOD}:{fingerprint_for_pubkey(public_key, suite=decoded_suite.suite_id)}":
        raise DidFileError(f"DID file at {path} names a DID that its public key does not derive")
    if payload.get("profile_root") != str(root):
        raise DidFileError(f"DID file at {path} was written for a different harness root")
    return payload


_STORE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def find_existing_identity(agent_id: str) -> Tuple[Optional[Keypair], Optional[dict]]:
    """Look up an already-provisioned identity without ever creating one.

    For long-running helpers (the MCP server) that must start even when no key
    is present. `agent_id` is a store name or a `did:integrity:` DID. Resolves
    the same key store as every other SDK entry point, relocating a legacy
    in-root key first. Returns (keypair or None, document or None).
    """
    name = agent_id.removeprefix(f"did:{_DID_METHOD}:")
    if not _STORE_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid identity name {agent_id!r}")
    profile_root = resolve_profile_root()
    store_home = key_store_for_profile(profile_root)
    if profile_root is not None:
        _relocate_legacy_identity(name, legacy_home=legacy_in_root_store(profile_root), store_home=store_home)
    root = store_home / name
    keypair = None
    for path in (root / "private_key.pem", root / "private.pem", root / f"{name}.pem"):
        if path.exists():
            keypair = Keypair.from_pem(path.read_bytes())
            break
    document = None
    for path in (root / "document.json", root / f"{name}.document.json"):
        if path.exists():
            try:
                document = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                document = None
            break
    return keypair, document


def _relocate_legacy_identity(agent_id: str, *, legacy_home: Path, store_home: Path) -> None:
    """Move one agent's key out of a harness root's legacy in-root store.

    Copy first (via `migrate_identity_store`, which verifies the source and
    refuses a mismatched destination), verify the copy derives the same DID,
    carry over the agent's non-secret state files (registration progress,
    primitives, nonces), then delete the in-root key. If anything disagrees the
    in-root copy is left untouched and the error propagates -- a key is never
    deleted unless an identical key is already readable at the destination.
    """
    legacy_dir = legacy_home / agent_id
    legacy_key = legacy_dir / "private_key.pem"
    if not legacy_key.exists():
        return
    store_home.mkdir(parents=True, exist_ok=True, mode=stat.S_IRWXU)
    expected_did = migrate_identity_store(agent_id, source_home=legacy_home, destination_home=store_home)
    destination = store_home / agent_id
    relocated_did, _, _ = _load_did_from_dir(destination)
    if relocated_did != expected_did:
        raise IdentityInconsistentError(f"relocated identity for {agent_id!r} does not match its source")
    os.chmod(destination, stat.S_IRWXU)
    for entry in legacy_dir.iterdir():
        if entry.is_file() and entry.name not in {"private_key.pem", "document.json"}:
            target = destination / entry.name
            if not target.exists():
                shutil.copy2(entry, target)
    legacy_key.unlink()
    (legacy_dir / "document.json").unlink(missing_ok=True)
    for entry in list(legacy_dir.iterdir()):
        target = destination / entry.name
        if entry.is_file() and target.exists() and target.read_bytes() == entry.read_bytes():
            entry.unlink()
    try:
        legacy_dir.rmdir()
    except OSError:
        pass  # non-secret leftovers that differ from the destination stay for manual review


class IdentityInconsistentError(RuntimeError):
    """Persisted DID state exists but cannot be safely resolved.

    Raised instead of silently regenerating a keypair. A prior version of this function treated
    a missing or mismatched `document.json` as license to call `Keypair.generate()` and
    overwrite `private_key.pem` -- which destroys the original signing key and mints a new DID,
    with no way back. Per docs/archive/2026-09/SPEC-v2.0.0-proposed.md §4.3: "Missing or inconsistent key state MUST
    fail closed. Ordinary startup MUST NOT generate a replacement key." A registered on-chain
    identity that loses its key this way cannot be recovered by regenerating one -- the new key
    derives a different DID that the chain has never heard of.
    """


def load_or_create_did(
    agent_id: Optional[str] = None,
    *,
    did_home_root: str | Path | None = None,
    legacy_home: str | Path | None = None,
    suite: str = DEFAULT_SUITE_ID,
) -> Tuple[str, Keypair, dict]:
    """
    Load the persisted DID/keypair for `agent_id`, or generate a fresh Ed25519 keypair and DID
    document if this is a genuinely new identity (neither file exists yet).

    `did_home_root` selects an explicit key store, normally `key_store_for_profile(root)` for a
    harness root. `legacy_home` names a pre-relocation in-root store to migrate from; when
    `did_home_root` is omitted it is derived from the harness root in effect. A key found there
    is relocated before anything else happens, so a legacy identity is never shadowed by a
    freshly generated one.

    Returns (did, keypair, did_document).

    Fails closed -- raises IdentityInconsistentError -- rather than regenerating whenever
    existing state cannot be trivially and losslessly resolved:
      - key present, document missing or unreadable: the document is reconstructible from the
        key with zero information loss, so this case is repaired in place, not treated as an
        error.
      - key present, document present but does not match the key: ambiguous (which one is
        wrong?) and destructive to guess at, so this fails closed untouched.
      - key missing, document present: the document cannot reconstruct the private key, so
        there is nothing safe to do but fail closed.
    Neither file existing is the only case that creates a new identity.
    """
    # NOTE: previously called a nonexistent `_agent_dir` (undefined anywhere in this
    # module) — a live NameError bug that no test caught because nothing exercised
    # load_or_create_did() yet. Fixed to call the module's actual public `agent_dir`.
    # Shadowing the module-level function name with this local variable is fine —
    # nothing below this line needs the function itself, only this specific path.
    owner_only_store = did_home_root is not None
    if did_home_root is None:
        default_profile_root = resolve_profile_root()
        store_home = key_store_for_profile(default_profile_root)
        owner_only_store = default_profile_root is not None and not os.getenv("INTEGRITY_DID_HOME")
        if legacy_home is None and default_profile_root is not None:
            legacy_home = legacy_in_root_store(default_profile_root)
    else:
        store_home = Path(did_home_root).expanduser()
    if legacy_home is not None:
        legacy_home = Path(legacy_home).expanduser()
        if legacy_home.resolve() != store_home.resolve():
            _relocate_legacy_identity(agent_id or "default", legacy_home=legacy_home, store_home=store_home)

    this_agent_dir = agent_dir(agent_id, did_home_root=store_home)
    this_agent_dir.parent.mkdir(parents=True, exist_ok=True, mode=stat.S_IRWXU)
    this_agent_dir.mkdir(parents=True, exist_ok=True, mode=stat.S_IRWXU)
    if owner_only_store:
        # A profile-scoped identity store contains a signing key. Keep its
        # directory boundary owner-only as well as the private-key file.
        os.chmod(this_agent_dir.parent, stat.S_IRWXU)
        os.chmod(this_agent_dir, stat.S_IRWXU)
    key_path = this_agent_dir / "private_key.pem"
    doc_path = this_agent_dir / "document.json"

    key_exists = key_path.exists()
    doc_exists = doc_path.exists()

    if key_exists and not doc_exists:
        # Losslessly recoverable: the document is pure derived data.
        keypair = Keypair.from_pem(key_path.read_bytes())
        doc = build_did_document(keypair.public_bytes(), suite=keypair.suite_id)
        doc_path.write_text(json.dumps(doc, indent=2) + "\n")
        return doc["id"], keypair, doc

    if key_exists and doc_exists:
        keypair = Keypair.from_pem(key_path.read_bytes())
        doc = json.loads(doc_path.read_text())
        expected_id = f"did:{_DID_METHOD}:{keypair.did_fingerprint()}"
        if doc.get("id") == expected_id:
            return doc["id"], keypair, doc
        raise IdentityInconsistentError(
            f"{doc_path} does not correspond to the key at {key_path}: "
            f"document claims '{doc.get('id')}' but the key derives "
            f"'{expected_id}'. "
            "Resolve manually -- this is not automatically repaired because either file could "
            "be the wrong one, and guessing risks replacing a registered identity's key."
        )

    if doc_exists and not key_exists:
        raise IdentityInconsistentError(
            f"{doc_path} exists but its private key at {key_path} is missing. "
            "A document cannot reconstruct a private key, so this cannot be auto-repaired. "
            "Restore the key from backup, or explicitly delete the document to start a new "
            "identity -- do not let this call silently mint a replacement key."
        )

    keypair = Keypair.generate(suite=suite)
    doc = build_did_document(keypair.public_bytes(), suite=keypair.suite_id)

    # Private key material: owner-read/write only.
    key_path.write_bytes(keypair.private_pem())
    os.chmod(str(key_path), stat.S_IRUSR | stat.S_IWUSR)
    doc_path.write_text(json.dumps(doc, indent=2) + "\n")

    return doc["id"], keypair, doc


def migrate_identity_store(agent_id: str, *, source_home: str | Path, destination_home: str | Path) -> str:
    """Copy one canonical DID identity to a new root without key regeneration.

    Migration is deliberately copy-only: the source remains the recovery
    copy, an existing destination is never overwritten, and inconsistent
    source/destination state fails closed. The returned DID is safe to record;
    private key bytes never leave this function or appear in diagnostics.
    """
    source = Path(source_home).expanduser() / agent_id
    destination = Path(destination_home).expanduser() / agent_id
    source_key = source / "private_key.pem"
    source_doc = source / "document.json"
    if not source_key.exists() or not source_doc.exists():
        raise IdentityInconsistentError(f"cannot migrate {agent_id!r}: source identity is incomplete")
    keypair = Keypair.from_pem(source_key.read_bytes())
    document = json.loads(source_doc.read_text(encoding="utf-8"))
    expected_did = f"did:{_DID_METHOD}:{keypair.did_fingerprint()}"
    if document.get("id") != expected_did:
        raise IdentityInconsistentError(f"cannot migrate {agent_id!r}: source document does not match its key")

    if destination.exists():
        destination_key = destination / "private_key.pem"
        destination_doc = destination / "document.json"
        if not destination_key.exists() and not destination_doc.exists():
            # A profile-scoped destination may already contain non-secret
            # state (for example bcc_nonce) created before the DID files were
            # relocated. Preserve that state and add the validated identity;
            # treating this state-only directory as corrupt would either block
            # safe migration or tempt callers to reset the nonce.
            shutil.copy2(source_key, destination_key)
            os.chmod(destination_key, stat.S_IRUSR | stat.S_IWUSR)
            shutil.copy2(source_doc, destination_doc)
            os.chmod(destination, stat.S_IRWXU)
            _merge_identity_registry(agent_id, source_home=Path(source_home), destination_home=Path(destination_home))
            return expected_did
        try:
            existing_did, _, _ = _load_did_from_dir(destination)
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise IdentityInconsistentError(f"cannot migrate {agent_id!r}: destination is inconsistent") from exc
        if existing_did != expected_did:
            raise IdentityInconsistentError(f"cannot migrate {agent_id!r}: destination DID mismatch")
        _merge_identity_registry(agent_id, source_home=Path(source_home), destination_home=Path(destination_home))
        return expected_did

    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{agent_id}.migration-", dir=destination.parent))
    try:
        os.chmod(staging, stat.S_IRWXU)
        staged_key = staging / "private_key.pem"
        staged_key.write_bytes(source_key.read_bytes())
        os.chmod(staged_key, stat.S_IRUSR | stat.S_IWUSR)
        (staging / "document.json").write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        # Refuse an overwrite if another process created the destination.
        try:
            os.mkdir(destination, stat.S_IRWXU)
        except FileExistsError:
            existing_did, _, _ = _load_did_from_dir(destination)
            if existing_did != expected_did:
                raise IdentityInconsistentError(f"cannot migrate {agent_id!r}: destination DID mismatch")
            _merge_identity_registry(agent_id, source_home=Path(source_home), destination_home=Path(destination_home))
            return expected_did
        shutil.copy2(staged_key, destination / "private_key.pem")
        os.chmod(destination / "private_key.pem", stat.S_IRUSR | stat.S_IWUSR)
        shutil.copy2(staging / "document.json", destination / "document.json")
        _merge_identity_registry(agent_id, source_home=Path(source_home), destination_home=Path(destination_home))
        return expected_did
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _load_did_from_dir(identity_dir: Path) -> Tuple[str, Keypair, dict]:
    keypair = Keypair.from_pem((identity_dir / "private_key.pem").read_bytes())
    document = json.loads((identity_dir / "document.json").read_text(encoding="utf-8"))
    expected = f"did:{_DID_METHOD}:{keypair.did_fingerprint()}"
    if document.get("id") != expected:
        raise IdentityInconsistentError(f"identity at {identity_dir} does not match its key")
    return expected, keypair, document


def _merge_identity_registry(agent_id: str, *, source_home: Path, destination_home: Path) -> None:
    """Copy only this agent's validated non-secret registry history."""
    source_path = source_home.expanduser() / "identity_registry.jsonl"
    if not source_path.exists():
        return
    destination_home = destination_home.expanduser()
    destination_home.mkdir(parents=True, exist_ok=True)
    destination_path = destination_home / "identity_registry.jsonl"
    existing = set(destination_path.read_text(encoding="utf-8").splitlines()) if destination_path.exists() else set()
    additions: list[str] = []
    for line in source_path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line in existing:
            continue
        record = json.loads(line)
        if record.get("agent_id") != agent_id:
            continue
        if any(secret in {str(key).lower() for key in record} for secret in ("private_key", "seed", "password", "bearer_token", "keystore")):
            raise IdentityInconsistentError("cannot migrate identity registry containing secret-bearing fields")
        additions.append(line)
    if additions:
        with destination_path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(additions) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
