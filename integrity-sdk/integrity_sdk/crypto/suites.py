"""Modular cryptographic signature suites and post-quantum agility for Integrity Protocol.

Implements the canonical `SignatureSuite` registry (SPEC §3.8, ADR-0003) decoupling
DIDs, policy packs, decision receipts, BCC commitments, and off-chain attestations
from any single hardcoded elliptic curve.

Security invariants:
1. **No Algorithm-Downgrade Surface:** Verification NEVER consults an untrusted
   wire header to choose an algorithm. Every public key is multicodec-tagged
   inside `publicKeyMultibase` (`z` + base58btc(multicodec_prefix || raw_pubkey)),
   so the suite is deterministically bound to the trusted/DID-committed key itself.
2. **Domain-Separated Hybrid `AND` Composition (`hybrid-ed25519-ml-dsa-65`):**
   Both classical Ed25519 and post-quantum NIST FIPS 204 ML-DSA-65 sign a
   domain-separated transcript:
       `b"integrity.hybrid.ed25519-mldsa65.v1\\x00" || message`
   Verification succeeds iff BOTH `Ed25519` AND `ML-DSA-65` verify (`V_ed && V_pq`).
   Transcript domain separation prevents signature-stripping attacks: slicing the
   64-byte Ed25519 component out of a hybrid signature produces a signature over
   the hybrid domain prefix, which never validates as a standalone Ed25519 signature
   over the bare `message`.
3. **Backward-Compatible Hash-Bound DIDs:**
   - `ed25519`: `fingerprint = sha256(raw_32B_pubkey)` (100% byte-identical to all
     existing `did:integrity:<64-hex>` identities).
   - Non-Ed25519 suites: `fingerprint = sha256(multicodec_prefix || raw_pubkey)`,
     preventing cross-suite public-key preimage confusion.
"""

from __future__ import annotations

import base64
import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, Tuple

import base58
import jcs
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed448, ed25519, mldsa

DEFAULT_SUITE_ID = "ed25519"
HYBRID_SUITE_ID = "hybrid-ed25519-ml-dsa-65"
HYBRID_TRANSCRIPT_DOMAIN = b"integrity.hybrid.ed25519-mldsa65.v1\x00"

HYBRID_PEM_HEADER = b"-----BEGIN INTEGRITY HYBRID PRIVATE KEY-----"
HYBRID_PEM_FOOTER = b"-----END INTEGRITY HYBRID PRIVATE KEY-----"


class UnsupportedSuiteError(ValueError):
    """Raised when an unknown or disabled cryptographic suite is requested."""


@dataclass(frozen=True)
class SuiteSpec:
    """Immutable metadata describing a registered cryptographic signature suite."""

    suite_id: str
    alg_id: int
    multicodec_prefix: bytes
    verification_method_type: str
    public_key_bytes: int
    signature_bytes: int
    quantum_resistant: bool
    hybrid: bool
    standard: str


class SignatureSuite(ABC):
    """Abstract base for a deterministic-verification asymmetric signature suite."""

    spec: SuiteSpec

    @property
    def suite_id(self) -> str:
        return self.spec.suite_id

    @property
    def alg_id(self) -> int:
        return self.spec.alg_id

    @property
    def multicodec_prefix(self) -> bytes:
        return self.spec.multicodec_prefix

    @property
    def verification_method_type(self) -> str:
        return self.spec.verification_method_type

    @property
    def public_key_bytes(self) -> int:
        return self.spec.public_key_bytes

    @property
    def signature_bytes(self) -> int:
        return self.spec.signature_bytes

    @abstractmethod
    def generate_private_key(self) -> Any:
        """Generate a fresh private key object for this suite."""

    @abstractmethod
    def public_bytes_from_private(self, private_key: Any) -> bytes:
        """Extract raw public key bytes of exact length `public_key_bytes`."""

    @abstractmethod
    def private_to_pem(self, private_key: Any) -> bytes:
        """Serialize private key to PEM bytes (PKCS#8 or Integrity Hybrid PEM)."""

    @abstractmethod
    def private_bytes_raw(self, private_key: Any) -> bytes:
        """Return canonical raw seed/private key bytes for internal derivation/equality."""

    @abstractmethod
    def sign(self, private_key: Any, message: bytes) -> bytes:
        """Produce raw signature bytes of exact length `signature_bytes`."""

    @abstractmethod
    def verify(self, public_key_bytes: bytes, message: bytes, signature: bytes) -> bool:
        """Verify `signature` over `message` against `public_key_bytes`. Never raises on bad sig."""


class _SingleKeyOpenSSLSuite(SignatureSuite):
    """Shared implementation for single-key PyCA `cryptography` suites (EdDSA & ML-DSA)."""

    def __init__(self, spec: SuiteSpec, priv_cls: Any, pub_cls: Any) -> None:
        self.spec = spec
        self._priv_cls = priv_cls
        self._pub_cls = pub_cls

    def generate_private_key(self) -> Any:
        return self._priv_cls.generate()

    def public_bytes_from_private(self, private_key: Any) -> bytes:
        return private_key.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )

    def private_to_pem(self, private_key: Any) -> bytes:
        return private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    def private_bytes_raw(self, private_key: Any) -> bytes:
        return private_key.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )

    def sign(self, private_key: Any, message: bytes) -> bytes:
        return private_key.sign(message)

    def verify(self, public_key_bytes: bytes, message: bytes, signature: bytes) -> bool:
        if len(public_key_bytes) != self.spec.public_key_bytes:
            return False
        if len(signature) != self.spec.signature_bytes:
            return False
        try:
            pub = self._pub_cls.from_public_bytes(public_key_bytes)
            pub.verify(signature, message)
            return True
        except (InvalidSignature, ValueError, TypeError):
            return False


@dataclass(frozen=True)
class HybridEd25519MlDsa65PrivateKey:
    """Composite private key pairing independent Ed25519 and NIST ML-DSA-65 keys."""

    ed25519_sk: ed25519.Ed25519PrivateKey
    mldsa65_sk: mldsa.MLDSA65PrivateKey


class HybridEd25519MlDsa65Suite(SignatureSuite):
    """Composite classical + post-quantum signature suite (`Ed25519` AND `ML-DSA-65`)."""

    spec = SuiteSpec(
        suite_id=HYBRID_SUITE_ID,
        alg_id=0x20,
        # Unsigned LEB128 varint for 0x1220 -> [0xa0, 0x24]
        multicodec_prefix=bytes([0xA0, 0x24]),
        verification_method_type="HybridEd25519MlDsa65VerificationKey2026",
        public_key_bytes=32 + 1952,
        signature_bytes=64 + 3309,
        quantum_resistant=True,
        hybrid=True,
        standard="RFC 8032 (Ed25519) + NIST FIPS 204 (ML-DSA-65) Composite",
    )

    def generate_private_key(self) -> HybridEd25519MlDsa65PrivateKey:
        return HybridEd25519MlDsa65PrivateKey(
            ed25519_sk=ed25519.Ed25519PrivateKey.generate(),
            mldsa65_sk=mldsa.MLDSA65PrivateKey.generate(),
        )

    def public_bytes_from_private(self, private_key: HybridEd25519MlDsa65PrivateKey) -> bytes:
        ed_pk = private_key.ed25519_sk.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        pq_pk = private_key.mldsa65_sk.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        return ed_pk + pq_pk

    def private_to_pem(self, private_key: HybridEd25519MlDsa65PrivateKey) -> bytes:
        ed_pem = private_key.ed25519_sk.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        pq_pem = private_key.mldsa65_sk.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        envelope = jcs.canonicalize(
            {
                "version": 1,
                "suite": HYBRID_SUITE_ID,
                "ed25519_pem": ed_pem,
                "ml_dsa_65_pem": pq_pem,
            }
        )
        b64 = base64.encodebytes(envelope).decode("ascii").strip()
        return (
            HYBRID_PEM_HEADER + b"\n" + b64.encode("ascii") + b"\n" + HYBRID_PEM_FOOTER + b"\n"
        )

    def private_bytes_raw(self, private_key: HybridEd25519MlDsa65PrivateKey) -> bytes:
        ed_raw = private_key.ed25519_sk.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        pq_raw = private_key.mldsa65_sk.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        return ed_raw + pq_raw

    def sign(self, private_key: HybridEd25519MlDsa65PrivateKey, message: bytes) -> bytes:
        transcript = HYBRID_TRANSCRIPT_DOMAIN + message
        sig_ed = private_key.ed25519_sk.sign(transcript)
        sig_pq = private_key.mldsa65_sk.sign(transcript)
        return sig_ed + sig_pq

    def verify(self, public_key_bytes: bytes, message: bytes, signature: bytes) -> bool:
        if len(public_key_bytes) != self.spec.public_key_bytes:
            return False
        if len(signature) != self.spec.signature_bytes:
            return False
        ed_pk_bytes = public_key_bytes[:32]
        pq_pk_bytes = public_key_bytes[32:]
        ed_sig = signature[:64]
        pq_sig = signature[64:]
        transcript = HYBRID_TRANSCRIPT_DOMAIN + message
        try:
            ed_pub = ed25519.Ed25519PublicKey.from_public_bytes(ed_pk_bytes)
            pq_pub = mldsa.MLDSA65PublicKey.from_public_bytes(pq_pk_bytes)
            ed_pub.verify(ed_sig, transcript)
            pq_pub.verify(pq_sig, transcript)
            return True
        except (InvalidSignature, ValueError, TypeError):
            return False


ED25519_SUITE = _SingleKeyOpenSSLSuite(
    SuiteSpec(
        suite_id="ed25519",
        alg_id=0x01,
        multicodec_prefix=bytes([0xED, 0x01]),
        verification_method_type="Ed25519VerificationKey2020",
        public_key_bytes=32,
        signature_bytes=64,
        quantum_resistant=False,
        hybrid=False,
        standard="RFC 8032 (Ed25519)",
    ),
    ed25519.Ed25519PrivateKey,
    ed25519.Ed25519PublicKey,
)

ED448_SUITE = _SingleKeyOpenSSLSuite(
    SuiteSpec(
        suite_id="ed448",
        alg_id=0x03,
        multicodec_prefix=bytes([0x83, 0x24]),
        verification_method_type="Ed448VerificationKey2020",
        public_key_bytes=57,
        signature_bytes=114,
        quantum_resistant=False,
        hybrid=False,
        standard="RFC 8032 (Ed448)",
    ),
    ed448.Ed448PrivateKey,
    ed448.Ed448PublicKey,
)

ML_DSA_44_SUITE = _SingleKeyOpenSSLSuite(
    SuiteSpec(
        suite_id="ml-dsa-44",
        alg_id=0x11,
        multicodec_prefix=bytes([0x90, 0x24]),
        verification_method_type="MlDsa44VerificationKey2024",
        public_key_bytes=1312,
        signature_bytes=2420,
        quantum_resistant=True,
        hybrid=False,
        standard="NIST FIPS 204 (ML-DSA-44, Category 2)",
    ),
    mldsa.MLDSA44PrivateKey,
    mldsa.MLDSA44PublicKey,
)

ML_DSA_65_SUITE = _SingleKeyOpenSSLSuite(
    SuiteSpec(
        suite_id="ml-dsa-65",
        alg_id=0x10,
        multicodec_prefix=bytes([0x91, 0x24]),
        verification_method_type="MlDsa65VerificationKey2024",
        public_key_bytes=1952,
        signature_bytes=3309,
        quantum_resistant=True,
        hybrid=False,
        standard="NIST FIPS 204 (ML-DSA-65, Category 3)",
    ),
    mldsa.MLDSA65PrivateKey,
    mldsa.MLDSA65PublicKey,
)

ML_DSA_87_SUITE = _SingleKeyOpenSSLSuite(
    SuiteSpec(
        suite_id="ml-dsa-87",
        alg_id=0x12,
        multicodec_prefix=bytes([0x92, 0x24]),
        verification_method_type="MlDsa87VerificationKey2024",
        public_key_bytes=2592,
        signature_bytes=4627,
        quantum_resistant=True,
        hybrid=False,
        standard="NIST FIPS 204 (ML-DSA-87, Category 5 / CNSA 2.0)",
    ),
    mldsa.MLDSA87PrivateKey,
    mldsa.MLDSA87PublicKey,
)

HYBRID_ED25519_ML_DSA_65_SUITE = HybridEd25519MlDsa65Suite()

_SUITES: Tuple[SignatureSuite, ...] = (
    ED25519_SUITE,
    ED448_SUITE,
    ML_DSA_44_SUITE,
    ML_DSA_65_SUITE,
    ML_DSA_87_SUITE,
    HYBRID_ED25519_ML_DSA_65_SUITE,
)

SUITE_REGISTRY: Dict[str, SignatureSuite] = {s.suite_id: s for s in _SUITES}
_MULTICODEC_TO_SUITE: Dict[bytes, SignatureSuite] = {s.multicodec_prefix: s for s in _SUITES}
_ALG_ID_TO_SUITE: Dict[int, SignatureSuite] = {s.alg_id: s for s in _SUITES}

_KEY_CLASS_TO_SUITE: Tuple[Tuple[type, SignatureSuite], ...] = (
    (ed25519.Ed25519PrivateKey, ED25519_SUITE),
    (ed448.Ed448PrivateKey, ED448_SUITE),
    (mldsa.MLDSA44PrivateKey, ML_DSA_44_SUITE),
    (mldsa.MLDSA65PrivateKey, ML_DSA_65_SUITE),
    (mldsa.MLDSA87PrivateKey, ML_DSA_87_SUITE),
    (HybridEd25519MlDsa65PrivateKey, HYBRID_ED25519_ML_DSA_65_SUITE),
)


def list_suites() -> Tuple[SignatureSuite, ...]:
    """Return all registered cryptographic signature suites in canonical order."""
    return _SUITES


def get_suite(suite_id: str) -> SignatureSuite:
    """Resolve a suite by canonical ID (e.g. `'ed25519'`, `'ml-dsa-65'`, `'hybrid-ed25519-ml-dsa-65'`)."""
    normalized = str(suite_id).strip().lower()
    suite = SUITE_REGISTRY.get(normalized)
    if suite is None:
        supported = ", ".join(SUITE_REGISTRY)
        raise UnsupportedSuiteError(f"unsupported signature suite {suite_id!r}; supported suites: {supported}")
    return suite


def get_suite_by_alg_id(alg_id: int) -> SignatureSuite:
    """Resolve a suite by numeric `alg_id` (matches `CryptoSuiteRegistry.sol`)."""
    suite = _ALG_ID_TO_SUITE.get(alg_id)
    if suite is None:
        raise UnsupportedSuiteError(f"unsupported signature suite alg_id 0x{alg_id:02x}")
    return suite


def suite_for_private_key(private_key: Any) -> SignatureSuite:
    """Identify the `SignatureSuite` owning an in-memory private key object."""
    for cls, suite in _KEY_CLASS_TO_SUITE:
        if isinstance(private_key, cls):
            return suite
    raise TypeError(
        f"Unsupported private key type {type(private_key).__name__!r}. "
        f"Refusing to load a key outside registered Integrity suites ({', '.join(SUITE_REGISTRY)})."
    )


def load_private_key_from_pem(pem_bytes: bytes) -> Tuple[SignatureSuite, Any]:
    """Load any supported PKCS#8 or Integrity Hybrid private key PEM without algorithm guessing."""
    if not isinstance(pem_bytes, (bytes, bytearray)):
        raise TypeError("pem_bytes must be bytes")
    stripped = bytes(pem_bytes).strip()
    if stripped.startswith(HYBRID_PEM_HEADER):
        if not stripped.endswith(HYBRID_PEM_FOOTER):
            raise ValueError("Malformed Integrity Hybrid PEM: missing footer")
        body_b64 = stripped[len(HYBRID_PEM_HEADER) : -len(HYBRID_PEM_FOOTER)].strip()
        try:
            payload = json.loads(base64.b64decode(body_b64, validate=False).decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"Malformed Integrity Hybrid PEM payload: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("version") != 1 or payload.get("suite") != HYBRID_SUITE_ID:
            raise ValueError("Unsupported Integrity Hybrid PEM envelope version or suite")
        ed_pem = payload.get("ed25519_pem")
        pq_pem = payload.get("ml_dsa_65_pem")
        if not isinstance(ed_pem, str) or not isinstance(pq_pem, str):
            raise ValueError("Integrity Hybrid PEM is missing component keys")
        ed_sk = serialization.load_pem_private_key(ed_pem.encode("ascii"), password=None)
        pq_sk = serialization.load_pem_private_key(pq_pem.encode("ascii"), password=None)
        if not isinstance(ed_sk, ed25519.Ed25519PrivateKey) or not isinstance(pq_sk, mldsa.MLDSA65PrivateKey):
            raise TypeError("Integrity Hybrid PEM component keys do not match Ed25519 + ML-DSA-65")
        return HYBRID_ED25519_ML_DSA_65_SUITE, HybridEd25519MlDsa65PrivateKey(ed25519_sk=ed_sk, mldsa65_sk=pq_sk)

    sk = serialization.load_pem_private_key(bytes(pem_bytes), password=None)
    suite = suite_for_private_key(sk)
    return suite, sk


def encode_multibase_pubkey(pubkey_bytes: bytes, suite_id: str = DEFAULT_SUITE_ID) -> str:
    """Encode raw public key bytes with the suite's multicodec prefix as base58btc multibase (`z...`)."""
    suite = get_suite(suite_id)
    if len(pubkey_bytes) != suite.public_key_bytes:
        raise ValueError(
            f"{suite.suite_id} public key must be {suite.public_key_bytes} bytes, got {len(pubkey_bytes)}"
        )
    return "z" + base58.b58encode(suite.multicodec_prefix + pubkey_bytes).decode("ascii")


def decode_multibase_pubkey(multibase: str) -> Tuple[SignatureSuite, bytes]:
    """Recover `(SignatureSuite, raw_pubkey_bytes)` deterministically from a multibase string.

    Fails closed (`ValueError`) on non-`z` multibase, unknown multicodec prefix, or
    any byte length mismatch against the suite's exact `public_key_bytes`.
    """
    if not isinstance(multibase, str) or not multibase.startswith("z"):
        raise ValueError("expected a base58btc multibase string starting with 'z'")
    try:
        raw = base58.b58decode(multibase[1:])
    except Exception as exc:
        raise ValueError(f"invalid base58btc multibase encoding: {exc}") from exc
    if len(raw) < 3:
        raise ValueError("multibase key is too short to hold a multicodec prefix and public key")
    prefix = raw[:2]
    suite = _MULTICODEC_TO_SUITE.get(prefix)
    if suite is None:
        raise ValueError(f"unsupported multicodec public key prefix 0x{prefix.hex()}")
    pubkey_bytes = raw[2:]
    if len(pubkey_bytes) != suite.public_key_bytes:
        raise ValueError(
            f"invalid {suite.suite_id} public key length: expected {suite.public_key_bytes}, got {len(pubkey_bytes)}"
        )
    return suite, pubkey_bytes


def compute_did_fingerprint(pubkey_bytes: bytes, suite_id: str = DEFAULT_SUITE_ID) -> str:
    """Compute the 64-hex SHA-256 fingerprint for `did:integrity:<fingerprint>`.

    - `ed25519`: `sha256(raw_32B_pubkey)` — preserves 100% byte compatibility with
      every deployed Integrity v1 identity and on-chain `AgentRegistry.register` record.
    - All other suites (`ml-dsa-65`, `hybrid-ed25519-ml-dsa-65`, `ed448`, etc.):
      `sha256(multicodec_prefix || raw_pubkey)` — domain-separated by multicodec
      prefix so keys across distinct algorithms have disjoint preimage spaces.
    """
    suite = get_suite(suite_id)
    if len(pubkey_bytes) != suite.public_key_bytes:
        raise ValueError(
            f"{suite.suite_id} public key must be {suite.public_key_bytes} bytes, got {len(pubkey_bytes)}"
        )
    if suite.suite_id == "ed25519":
        return hashlib.sha256(pubkey_bytes).hexdigest()
    return hashlib.sha256(suite.multicodec_prefix + pubkey_bytes).hexdigest()


def verify_with_multibase(multibase_pubkey: str, message: bytes, signature: bytes) -> bool:
    """Verify `signature` over `message` using the suite encoded in `multibase_pubkey`."""
    try:
        suite, pubkey_bytes = decode_multibase_pubkey(multibase_pubkey)
    except ValueError:
        return False
    return suite.verify(pubkey_bytes, message, signature)


__all__ = [
    "DEFAULT_SUITE_ID",
    "ED25519_SUITE",
    "ED448_SUITE",
    "HYBRID_ED25519_ML_DSA_65_SUITE",
    "HYBRID_PEM_FOOTER",
    "HYBRID_PEM_HEADER",
    "HYBRID_SUITE_ID",
    "HYBRID_TRANSCRIPT_DOMAIN",
    "HybridEd25519MlDsa65PrivateKey",
    "HybridEd25519MlDsa65Suite",
    "ML_DSA_44_SUITE",
    "ML_DSA_65_SUITE",
    "ML_DSA_87_SUITE",
    "SUITE_REGISTRY",
    "SignatureSuite",
    "SuiteSpec",
    "UnsupportedSuiteError",
    "compute_did_fingerprint",
    "decode_multibase_pubkey",
    "encode_multibase_pubkey",
    "get_suite",
    "get_suite_by_alg_id",
    "list_suites",
    "load_private_key_from_pem",
    "suite_for_private_key",
    "verify_with_multibase",
]
