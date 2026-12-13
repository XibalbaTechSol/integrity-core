//! Modular cryptographic signature suites for `integrity-oracle` (SPEC §3.8, ADR-0003).
//!
//! Decouples agent authentication and off-chain DID proof-of-possession from a single
//! hardcoded elliptic curve. Supports:
//! - `ed25519` (`0xed 0x01`, 32B pk, 64B sig)
//! - `ml-dsa-44` (`0x90 0x24`, 1312B pk, 2420B sig, NIST FIPS 204 Category 2)
//! - `ml-dsa-65` (`0x91 0x24`, 1952B pk, 3309B sig, NIST FIPS 204 Category 3)
//! - `ml-dsa-87` (`0x92 0x24`, 2592B pk, 4627B sig, NIST FIPS 204 Category 5 / CNSA 2.0)
//! - `hybrid-ed25519-ml-dsa-65` (`0xa0 0x24`, 1984B pk, 3373B sig, strict `AND` over
//!   `b"integrity.hybrid.ed25519-mldsa65.v1\x00" || message`)
//!
//! Known parity gap: the Python SDK registry also offers `ed448`
//! (`0x83 0x24`, 57B pk, 114B sig), so the Python oracle accepts ed448 subject
//! keys this crate refuses as an unsupported multicodec prefix. aws-lc-rs 1.17
//! exposes no ED448 verification algorithm; closing this needs a new crypto
//! dependency (owner decision), not a workaround.
//!
//! **No Algorithm Downgrade:** Verification always dispatches from the multicodec prefix
//! stored in the registered agent record (`agents.ed25519_pubkey` BYTEA), never from an
//! untrusted claim in the incoming HTTP request.

use aws_lc_rs::signature::UnparsedPublicKey;
use aws_lc_rs::unstable::signature::{ML_DSA_44, ML_DSA_65, ML_DSA_87};
use ed25519_dalek::{Signature as EdSignature, Verifier as EdVerifier, VerifyingKey as EdVerifyingKey};
use sha2::{Digest, Sha256};

pub const HYBRID_TRANSCRIPT_DOMAIN: &[u8] = b"integrity.hybrid.ed25519-mldsa65.v1\x00";

/// RFC 5280 SubjectPublicKeyInfo ASN.1 DER headers for raw NIST FIPS 204 ML-DSA public keys.
const SPKI_PREFIX_ML_DSA_44: [u8; 22] = [
    0x30, 0x82, 0x05, 0x32, 0x30, 0x0b, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x03,
    0x11, 0x03, 0x82, 0x05, 0x21, 0x00,
];
const SPKI_PREFIX_ML_DSA_65: [u8; 22] = [
    0x30, 0x82, 0x07, 0xb2, 0x30, 0x0b, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x03,
    0x12, 0x03, 0x82, 0x07, 0xa1, 0x00,
];
const SPKI_PREFIX_ML_DSA_87: [u8; 22] = [
    0x30, 0x82, 0x0a, 0x32, 0x30, 0x0b, 0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x03,
    0x13, 0x03, 0x82, 0x0a, 0x21, 0x00,
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SuiteKind {
    Ed25519,
    MlDsa44,
    MlDsa65,
    MlDsa87,
    HybridEd25519MlDsa65,
}

impl SuiteKind {
    pub fn suite_id(self) -> &'static str {
        match self {
            Self::Ed25519 => "ed25519",
            Self::MlDsa44 => "ml-dsa-44",
            Self::MlDsa65 => "ml-dsa-65",
            Self::MlDsa87 => "ml-dsa-87",
            Self::HybridEd25519MlDsa65 => "hybrid-ed25519-ml-dsa-65",
        }
    }

    pub fn multicodec_prefix(self) -> [u8; 2] {
        match self {
            Self::Ed25519 => [0xed, 0x01],
            Self::MlDsa44 => [0x90, 0x24],
            Self::MlDsa65 => [0x91, 0x24],
            Self::MlDsa87 => [0x92, 0x24],
            Self::HybridEd25519MlDsa65 => [0xa0, 0x24],
        }
    }

    pub fn public_key_bytes(self) -> usize {
        match self {
            Self::Ed25519 => 32,
            Self::MlDsa44 => 1312,
            Self::MlDsa65 => 1952,
            Self::MlDsa87 => 2592,
            Self::HybridEd25519MlDsa65 => 32 + 1952,
        }
    }

    pub fn signature_bytes(self) -> usize {
        match self {
            Self::Ed25519 => 64,
            Self::MlDsa44 => 2420,
            Self::MlDsa65 => 3309,
            Self::MlDsa87 => 4627,
            Self::HybridEd25519MlDsa65 => 64 + 3309,
        }
    }

    pub fn from_multicodec(prefix: [u8; 2]) -> Option<Self> {
        match prefix {
            [0xed, 0x01] => Some(Self::Ed25519),
            [0x90, 0x24] => Some(Self::MlDsa44),
            [0x91, 0x24] => Some(Self::MlDsa65),
            [0x92, 0x24] => Some(Self::MlDsa87),
            [0xa0, 0x24] => Some(Self::HybridEd25519MlDsa65),
            _ => None,
        }
    }
}

#[derive(Debug, thiserror::Error)]
pub enum SuiteError {
    #[error("invalid multibase key: {0}")]
    MalformedMultibase(String),
    #[error("unsupported multicodec prefix 0x{0:02x}{1:02x}")]
    UnsupportedMulticodec(u8, u8),
    #[error("invalid {suite} public key length: expected {expected}, got {actual}")]
    BadPublicKeyLength {
        suite: &'static str,
        expected: usize,
        actual: usize,
    },
    #[error("invalid {suite} signature length: expected {expected}, got {actual}")]
    BadSignatureLength {
        suite: &'static str,
        expected: usize,
        actual: usize,
    },
    #[error("malformed {suite} public key: {detail}")]
    MalformedPublicKey { suite: &'static str, detail: String },
    #[error("invalid hex: {0}")]
    Hex(#[from] hex::FromHexError),
}

fn strip_0x(s: &str) -> &str {
    s.strip_prefix("0x").unwrap_or(s)
}

/// Decodes a `z`-prefixed base58btc multibase string into `(suite, multicodec_prefixed_bytes, raw_pubkey_bytes)`.
pub fn decode_multibase_pubkey(multibase: &str) -> Result<(SuiteKind, Vec<u8>, Vec<u8>), SuiteError> {
    let encoded = multibase
        .strip_prefix('z')
        .ok_or_else(|| SuiteError::MalformedMultibase("expected base58btc prefix 'z'".into()))?;
    let decoded = bs58::decode(encoded)
        .into_vec()
        .map_err(|e| SuiteError::MalformedMultibase(e.to_string()))?;
    if decoded.len() < 3 {
        return Err(SuiteError::MalformedMultibase("multibase key too short".into()));
    }
    let prefix = [decoded[0], decoded[1]];
    let suite = SuiteKind::from_multicodec(prefix)
        .ok_or(SuiteError::UnsupportedMulticodec(prefix[0], prefix[1]))?;
    let raw = decoded[2..].to_vec();
    if raw.len() != suite.public_key_bytes() {
        return Err(SuiteError::BadPublicKeyLength {
            suite: suite.suite_id(),
            expected: suite.public_key_bytes(),
            actual: raw.len(),
        });
    }
    Ok((suite, decoded, raw))
}

/// Computes the 64-hex SHA-256 fingerprint for `did:integrity:<fingerprint>`:
/// - `Ed25519`: `sha256(raw_32B_pubkey)` (100% backward-compatible with v1 DIDs)
/// - All other suites: `sha256(multicodec_prefix || raw_pubkey)` (domain-separated)
pub fn compute_did_fingerprint(suite: SuiteKind, raw_pubkey: &[u8]) -> Result<String, SuiteError> {
    if raw_pubkey.len() != suite.public_key_bytes() {
        return Err(SuiteError::BadPublicKeyLength {
            suite: suite.suite_id(),
            expected: suite.public_key_bytes(),
            actual: raw_pubkey.len(),
        });
    }
    let digest = match suite {
        SuiteKind::Ed25519 => Sha256::digest(raw_pubkey),
        other => {
            let mut hasher = Sha256::new();
            hasher.update(other.multicodec_prefix());
            hasher.update(raw_pubkey);
            hasher.finalize()
        }
    };
    Ok(hex::encode(digest))
}

/// Verifies raw `sig_bytes` over `message` under `suite` and `raw_pubkey`.
pub fn verify_raw(
    suite: SuiteKind,
    raw_pubkey: &[u8],
    message: &[u8],
    sig_bytes: &[u8],
) -> Result<bool, SuiteError> {
    if raw_pubkey.len() != suite.public_key_bytes() {
        return Err(SuiteError::BadPublicKeyLength {
            suite: suite.suite_id(),
            expected: suite.public_key_bytes(),
            actual: raw_pubkey.len(),
        });
    }
    if sig_bytes.len() != suite.signature_bytes() {
        return Err(SuiteError::BadSignatureLength {
            suite: suite.suite_id(),
            expected: suite.signature_bytes(),
            actual: sig_bytes.len(),
        });
    }

    match suite {
        SuiteKind::Ed25519 => {
            let pk_arr: [u8; 32] = raw_pubkey.try_into().unwrap();
            let vk = EdVerifyingKey::from_bytes(&pk_arr).map_err(|e| SuiteError::MalformedPublicKey {
                suite: suite.suite_id(),
                detail: e.to_string(),
            })?;
            let sig_arr: [u8; 64] = sig_bytes.try_into().unwrap();
            let sig = EdSignature::from_bytes(&sig_arr);
            Ok(vk.verify(message, &sig).is_ok())
        }
        SuiteKind::MlDsa44 => {
            let mut spki = Vec::with_capacity(SPKI_PREFIX_ML_DSA_44.len() + raw_pubkey.len());
            spki.extend_from_slice(&SPKI_PREFIX_ML_DSA_44);
            spki.extend_from_slice(raw_pubkey);
            Ok(UnparsedPublicKey::new(&ML_DSA_44, &spki).verify(message, sig_bytes).is_ok())
        }
        SuiteKind::MlDsa65 => {
            let mut spki = Vec::with_capacity(SPKI_PREFIX_ML_DSA_65.len() + raw_pubkey.len());
            spki.extend_from_slice(&SPKI_PREFIX_ML_DSA_65);
            spki.extend_from_slice(raw_pubkey);
            Ok(UnparsedPublicKey::new(&ML_DSA_65, &spki).verify(message, sig_bytes).is_ok())
        }
        SuiteKind::MlDsa87 => {
            let mut spki = Vec::with_capacity(SPKI_PREFIX_ML_DSA_87.len() + raw_pubkey.len());
            spki.extend_from_slice(&SPKI_PREFIX_ML_DSA_87);
            spki.extend_from_slice(raw_pubkey);
            Ok(UnparsedPublicKey::new(&ML_DSA_87, &spki).verify(message, sig_bytes).is_ok())
        }
        SuiteKind::HybridEd25519MlDsa65 => {
            let ed_pk_arr: [u8; 32] = raw_pubkey[..32].try_into().unwrap();
            let ed_vk = EdVerifyingKey::from_bytes(&ed_pk_arr).map_err(|e| SuiteError::MalformedPublicKey {
                suite: suite.suite_id(),
                detail: e.to_string(),
            })?;
            let mut pq_spki = Vec::with_capacity(SPKI_PREFIX_ML_DSA_65.len() + 1952);
            pq_spki.extend_from_slice(&SPKI_PREFIX_ML_DSA_65);
            pq_spki.extend_from_slice(&raw_pubkey[32..]);

            let ed_sig_arr: [u8; 64] = sig_bytes[..64].try_into().unwrap();
            let ed_sig = EdSignature::from_bytes(&ed_sig_arr);
            let pq_sig = &sig_bytes[64..];

            let mut transcript = Vec::with_capacity(HYBRID_TRANSCRIPT_DOMAIN.len() + message.len());
            transcript.extend_from_slice(HYBRID_TRANSCRIPT_DOMAIN);
            transcript.extend_from_slice(message);

            let ed_ok = ed_vk.verify(&transcript, &ed_sig).is_ok();
            let pq_ok = UnparsedPublicKey::new(&ML_DSA_65, &pq_spki)
                .verify(&transcript, pq_sig)
                .is_ok();
            Ok(ed_ok && pq_ok)
        }
    }
}

/// Verifies `signature_hex` against `stored_pubkey` (`BYTEA` from `agents.ed25519_pubkey`):
/// - 32 raw bytes: legacy `Ed25519`
/// - Multicodec-prefixed (`[0xed, 0x01]`, `[0x90, 0x24]`, `[0x91, 0x24]`, `[0x92, 0x24]`, `[0xa0, 0x24]`):
///   dispatches to the exact encoded suite.
pub fn verify_stored_pubkey_hex(
    message: &[u8],
    signature_hex: &str,
    stored_pubkey_hex: &str,
) -> Result<bool, SuiteError> {
    let stored = hex::decode(strip_0x(stored_pubkey_hex))?;
    let sig_bytes = hex::decode(strip_0x(signature_hex))?;
    if stored.len() == 32 {
        return verify_raw(SuiteKind::Ed25519, &stored, message, &sig_bytes);
    }
    if stored.len() < 3 {
        return Err(SuiteError::BadPublicKeyLength {
            suite: "unknown",
            expected: 32,
            actual: stored.len(),
        });
    }
    let prefix = [stored[0], stored[1]];
    let suite = SuiteKind::from_multicodec(prefix)
        .ok_or(SuiteError::UnsupportedMulticodec(prefix[0], prefix[1]))?;
    verify_raw(suite, &stored[2..], message, &sig_bytes)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    const GOLDEN_JSON: &str = include_str!("../../tests/fixtures/modular_crypto_vectors.json");

    #[test]
    fn verifies_all_python_openssl35_nist_pqc_and_hybrid_vectors() {
        let doc: Value = serde_json::from_str(GOLDEN_JSON).unwrap();
        let msg = doc["message_utf8"].as_str().unwrap().as_bytes();
        let suites = doc["suites"].as_object().unwrap();

        for (suite_name, entry) in suites {
            let expected_did = entry["did"].as_str().unwrap();
            let mb = entry["public_key_multibase"].as_str().unwrap();
            let sig_hex = entry["signature_hex"].as_str().unwrap();

            let (suite, multicodec_bytes, raw_pk) = decode_multibase_pubkey(mb).unwrap();
            assert_eq!(suite.suite_id(), suite_name);

            let fp = compute_did_fingerprint(suite, &raw_pk).unwrap();
            assert_eq!(format!("did:integrity:{fp}"), expected_did, "DID mismatch for {suite_name}");

            let sig_bytes = hex::decode(sig_hex).unwrap();
            assert!(
                verify_raw(suite, &raw_pk, msg, &sig_bytes).unwrap(),
                "Python signature failed Rust verification for {suite_name}"
            );

            // Also verify via stored BYTEA hex path
            let stored_hex = if suite == SuiteKind::Ed25519 {
                hex::encode(&raw_pk)
            } else {
                hex::encode(&multicodec_bytes)
            };
            assert!(verify_stored_pubkey_hex(msg, sig_hex, &stored_hex).unwrap());

            // Tampered message MUST fail
            assert!(!verify_raw(suite, &raw_pk, b"tampered", &sig_bytes).unwrap());
        }
    }

    #[test]
    fn hybrid_rejects_corrupted_either_half_and_resists_stripping() {
        let doc: Value = serde_json::from_str(GOLDEN_JSON).unwrap();
        let msg = doc["message_utf8"].as_str().unwrap().as_bytes();
        let hyb = &doc["suites"]["hybrid-ed25519-ml-dsa-65"];
        let (_, _, raw_pk) = decode_multibase_pubkey(hyb["public_key_multibase"].as_str().unwrap()).unwrap();
        let sig_bytes = hex::decode(hyb["signature_hex"].as_str().unwrap()).unwrap();

        // Corrupt Ed25519 half only -> fails
        let mut bad_ed = sig_bytes.clone();
        bad_ed[0] ^= 0x01;
        assert!(!verify_raw(SuiteKind::HybridEd25519MlDsa65, &raw_pk, msg, &bad_ed).unwrap());

        // Corrupt ML-DSA-65 half only -> fails
        let mut bad_pq = sig_bytes.clone();
        bad_pq[128] ^= 0x01;
        assert!(!verify_raw(SuiteKind::HybridEd25519MlDsa65, &raw_pk, msg, &bad_pq).unwrap());

        // Signature-stripping attack: first 64 bytes replayed as standalone Ed25519 -> fails
        assert!(!verify_raw(SuiteKind::Ed25519, &raw_pk[..32], msg, &sig_bytes[..64]).unwrap());
    }
}
