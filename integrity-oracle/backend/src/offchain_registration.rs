//! Off-chain agent registration: proof of possession without gas.
//!
//! On-chain registration (`POST /v1/agent/register`) is reserved for agents that use
//! smart contracts: it re-verifies a seven-address PrimitiveSet against
//! `XibalbaAgentRegistry` and requires an anchored genesis memory root. Most agents
//! (Shield-protected devices, Cortex-backed coding agents) never touch a contract, and
//! making them pay gas just to send signed telemetry is friction with no security
//! benefit — the DID already commits to the key.
//!
//! `did:integrity:<hex>` is `sha256(raw 32-byte Ed25519 pubkey)` (integrity_sdk/did.py
//! `fingerprint_for_pubkey`). So an agent proves it owns a DID by (1) presenting the
//! pubkey whose hash IS the DID and (2) signing a domain-separated, timestamped
//! statement with the matching private key. Nothing here trusts the client's word.
//!
//! The signed message is RFC 8785 canonical JSON of:
//!
//! ```json
//! {"did": "...", "domain": "integrity.agent.register.offchain.v1",
//!  "ed25519_pubkey_hex": "<64 lowercase hex, no 0x>", "timestamp": <unix seconds>}
//! ```
//!
//! The domain tag stops a signature made for telemetry, BCC, or DNS verification from
//! being replayed as a registration proof (and vice versa). Replaying a *registration*
//! proof is harmless — it can only re-register the same key to the same DID, which is
//! idempotent — so a freshness window bounds it without a nonce table.

use serde_json::json;
use sha2::{Digest, Sha256};

use crate::crypto::{
    canonical_json_bytes,
    ed25519::verify_ed25519_signature,
    suites::{compute_did_fingerprint, decode_multibase_pubkey, verify_raw, SuiteKind},
};

pub const DOMAIN: &str = "integrity.agent.register.offchain.v1";
pub const MODULAR_DOMAIN: &str = "integrity.agent.register.offchain.v2";
/// Domain tag for the `POST /v1/xns/claim` proof of possession. The signed statement
/// additionally binds the claimed `handle`, so a proof cannot be replayed for a
/// different handle (and the distinct domain stops a registration proof being
/// replayed as a claim, or vice versa).
pub const XNS_CLAIM_DOMAIN: &str = "integrity.xns.claim.v1";
pub const DID_PREFIX: &str = "did:integrity:";
/// Accepted clock skew, either direction. Five minutes matches common signed-request
/// practice and tolerates an unsynchronised laptop clock.
pub const MAX_SKEW_SECS: i64 = 300;
/// A proven Ed25519 key is tier 1 everywhere (spec Part 4, "Tier and evidence"): possession
/// of the key is the tier-1 evidence. DNS/GitHub/TEE verification raises it further.
pub const OFFCHAIN_TIER: i32 = 1;

#[derive(Debug, thiserror::Error, PartialEq, Eq)]
pub enum ProofError {
    #[error("did must be 'did:integrity:' followed by 64 lowercase hex characters")]
    MalformedDid,
    #[error("ed25519_pubkey_hex must be 32 bytes of hex")]
    MalformedPubkey,
    #[error("did does not match sha256(ed25519_pubkey)")]
    DidKeyMismatch,
    #[error("timestamp is outside the accepted {MAX_SKEW_SECS}s window")]
    Stale,
    #[error("signature is malformed")]
    MalformedSignature,
    #[error("signature does not verify")]
    BadSignature,
}

/// Lowercase, `0x`-stripped hex — the single form both sides sign over.
pub fn normalize_hex(h: &str) -> String {
    h.strip_prefix("0x").unwrap_or(h).to_ascii_lowercase()
}

/// The exact bytes a client signs. Exposed so tests and clients agree on one encoding.
pub fn signing_message(did: &str, pubkey_hex: &str, timestamp: i64) -> Vec<u8> {
    canonical_json_bytes(&json!({
        "did": did,
        "domain": DOMAIN,
        "ed25519_pubkey_hex": normalize_hex(pubkey_hex),
        "timestamp": timestamp,
    }))
}

/// The exact bytes a modular-suite client signs (`pubkey_multibase` under v2 domain).
pub fn modular_signing_message(did: &str, pubkey_multibase: &str, timestamp: i64) -> Vec<u8> {
    canonical_json_bytes(&json!({
        "did": did,
        "domain": MODULAR_DOMAIN,
        "pubkey_multibase": pubkey_multibase,
        "timestamp": timestamp,
    }))
}

/// The exact bytes an XNS-claim client signs (Ed25519 form). `agent_id` is the DID
/// being claimed for; the handle is inside the signed payload.
pub fn xns_claim_signing_message(
    agent_id: &str,
    handle: &str,
    pubkey_hex: &str,
    timestamp: i64,
) -> Vec<u8> {
    canonical_json_bytes(&json!({
        "agent_id": agent_id,
        "domain": XNS_CLAIM_DOMAIN,
        "ed25519_pubkey_hex": normalize_hex(pubkey_hex),
        "handle": handle,
        "timestamp": timestamp,
    }))
}

/// The exact bytes a modular-suite XNS-claim client signs (`pubkey_multibase` form,
/// same domain; the pubkey field name is what distinguishes the two encodings).
pub fn xns_claim_modular_signing_message(
    agent_id: &str,
    handle: &str,
    pubkey_multibase: &str,
    timestamp: i64,
) -> Vec<u8> {
    canonical_json_bytes(&json!({
        "agent_id": agent_id,
        "domain": XNS_CLAIM_DOMAIN,
        "handle": handle,
        "pubkey_multibase": pubkey_multibase,
        "timestamp": timestamp,
    }))
}

/// Verifies a modular-suite off-chain registration proof (`ml-dsa-44`/`65`/`87`,
/// `hybrid-ed25519-ml-dsa-65`, or `ed25519` multibase) and returns the bytes to persist
/// in `agents.ed25519_pubkey` (32 raw bytes for Ed25519; multicodec-prefixed bytes for PQC/hybrid).
pub fn verify_modular_proof(
    did: &str,
    pubkey_multibase: &str,
    timestamp: i64,
    signature_hex: &str,
    now: i64,
) -> Result<Vec<u8>, ProofError> {
    let message = modular_signing_message(did, pubkey_multibase, timestamp);
    verify_modular_proof_over(did, pubkey_multibase, timestamp, signature_hex, now, &message)
}

/// Verifies a modular-suite XNS claim proof: same DID/key/freshness checks as
/// registration, over the handle-binding claim statement.
pub fn verify_xns_claim_modular_proof(
    agent_id: &str,
    handle: &str,
    pubkey_multibase: &str,
    timestamp: i64,
    signature_hex: &str,
    now: i64,
) -> Result<Vec<u8>, ProofError> {
    let message = xns_claim_modular_signing_message(agent_id, handle, pubkey_multibase, timestamp);
    verify_modular_proof_over(agent_id, pubkey_multibase, timestamp, signature_hex, now, &message)
}

fn verify_modular_proof_over(
    did: &str,
    pubkey_multibase: &str,
    timestamp: i64,
    signature_hex: &str,
    now: i64,
    message: &[u8],
) -> Result<Vec<u8>, ProofError> {
    let fingerprint = did.strip_prefix(DID_PREFIX).ok_or(ProofError::MalformedDid)?;
    if fingerprint.len() != 64
        || !fingerprint.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(ProofError::MalformedDid);
    }

    let (suite, multicodec_prefixed, raw_pubkey) =
        decode_multibase_pubkey(pubkey_multibase).map_err(|_| ProofError::MalformedPubkey)?;
    let expected_fp = compute_did_fingerprint(suite, &raw_pubkey).map_err(|_| ProofError::MalformedPubkey)?;
    if expected_fp != fingerprint {
        return Err(ProofError::DidKeyMismatch);
    }

    if (now - timestamp).abs() > MAX_SKEW_SECS {
        return Err(ProofError::Stale);
    }

    let sig_norm = normalize_hex(signature_hex);
    let sig_bytes = hex::decode(&sig_norm).map_err(|_| ProofError::MalformedSignature)?;
    match verify_raw(suite, &raw_pubkey, message, &sig_bytes) {
        Ok(true) => Ok(if suite == SuiteKind::Ed25519 {
            raw_pubkey
        } else {
            multicodec_prefixed
        }),
        Ok(false) => Err(ProofError::BadSignature),
        Err(crate::crypto::suites::SuiteError::MalformedPublicKey { .. }) => Err(ProofError::MalformedPubkey),
        Err(_) => Err(ProofError::MalformedSignature),
    }
}

/// Verifies an off-chain registration proof and returns the raw pubkey bytes to store.
/// Checks run cheapest-first; every failure is a distinct error so clients can fix it.
pub fn verify_proof(
    did: &str,
    pubkey_hex: &str,
    timestamp: i64,
    signature_hex: &str,
    now: i64,
) -> Result<Vec<u8>, ProofError> {
    let message = signing_message(did, pubkey_hex, timestamp);
    verify_proof_over(did, pubkey_hex, timestamp, signature_hex, now, &message)
}

/// Verifies an XNS claim proof for a v2 *subject* DID (`did:integrity:agent:…`).
/// Subject identifiers are random and commit to no single key, so there is no
/// fingerprint check: the caller supplies the subject document's current
/// subject-role public key (raw Ed25519 bytes, resolved server-side from the
/// stored document) and the signature is verified against that key over the
/// same claim statement a legacy claimant signs.
pub fn verify_xns_claim_subject_proof(
    agent_id: &str,
    handle: &str,
    subject_pubkey_raw: &[u8],
    timestamp: i64,
    signature_hex: &str,
    now: i64,
) -> Result<Vec<u8>, ProofError> {
    if subject_pubkey_raw.len() != 32 {
        return Err(ProofError::MalformedPubkey);
    }
    let pubkey_hex = hex::encode(subject_pubkey_raw);
    let message = xns_claim_signing_message(agent_id, handle, &pubkey_hex, timestamp);
    if (now - timestamp).abs() > MAX_SKEW_SECS {
        return Err(ProofError::Stale);
    }
    match verify_ed25519_signature(&message, signature_hex, &pubkey_hex) {
        Ok(true) => Ok(subject_pubkey_raw.to_vec()),
        Ok(false) => Err(ProofError::BadSignature),
        Err(_) => Err(ProofError::MalformedSignature),
    }
}

/// Verifies an Ed25519 XNS claim proof: same DID/key/freshness checks as
/// registration, over the handle-binding claim statement.
pub fn verify_xns_claim_proof(
    agent_id: &str,
    handle: &str,
    pubkey_hex: &str,
    timestamp: i64,
    signature_hex: &str,
    now: i64,
) -> Result<Vec<u8>, ProofError> {
    let message = xns_claim_signing_message(agent_id, handle, pubkey_hex, timestamp);
    verify_proof_over(agent_id, pubkey_hex, timestamp, signature_hex, now, &message)
}

fn verify_proof_over(
    did: &str,
    pubkey_hex: &str,
    timestamp: i64,
    signature_hex: &str,
    now: i64,
    message: &[u8],
) -> Result<Vec<u8>, ProofError> {
    let fingerprint = did.strip_prefix(DID_PREFIX).ok_or(ProofError::MalformedDid)?;
    if fingerprint.len() != 64
        || !fingerprint.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(ProofError::MalformedDid);
    }

    let pubkey_norm = normalize_hex(pubkey_hex);
    let pubkey = hex::decode(&pubkey_norm).map_err(|_| ProofError::MalformedPubkey)?;
    if pubkey.len() != 32 {
        return Err(ProofError::MalformedPubkey);
    }
    if hex::encode(Sha256::digest(&pubkey)) != fingerprint {
        return Err(ProofError::DidKeyMismatch);
    }

    if (now - timestamp).abs() > MAX_SKEW_SECS {
        return Err(ProofError::Stale);
    }

    match verify_ed25519_signature(message, signature_hex, &pubkey_norm) {
        Ok(true) => Ok(pubkey),
        Ok(false) => Err(ProofError::BadSignature),
        // The pubkey already decoded to 32 bytes above, so an error here is the signature
        // (bad hex / wrong length) or a point that isn't a valid curve point.
        Err(crate::crypto::ed25519::Ed25519Error::MalformedPublicKey(_)) => {
            Err(ProofError::MalformedPubkey)
        }
        Err(_) => Err(ProofError::MalformedSignature),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ed25519_dalek::{Signer, SigningKey};

    const NOW: i64 = 1_800_000_000;

    /// Ed25519 public key (lowercase hex) of seed `[7u8; 32]`. The Python SDK test pins the
    /// same bytes, so both languages provably agree on the key and the signed message.
    const GOLDEN_PUBKEY_SEED7_HEX: &str = "ea4a6c63e29c520abef5507b132ec5f9954776aebebe7b92421eea691446d22c";

    fn agent(seed: u8) -> (SigningKey, String, String) {
        let sk = SigningKey::from_bytes(&[seed; 32]);
        let pk = sk.verifying_key().to_bytes();
        let did = format!("{DID_PREFIX}{}", hex::encode(Sha256::digest(pk)));
        (sk, did, hex::encode(pk))
    }

    fn sign(sk: &SigningKey, did: &str, pk_hex: &str, ts: i64) -> String {
        hex::encode(sk.sign(&signing_message(did, pk_hex, ts)).to_bytes())
    }

    #[test]
    fn valid_proof_returns_the_pubkey() {
        let (sk, did, pk) = agent(7);
        let sig = sign(&sk, &did, &pk, NOW);
        assert_eq!(verify_proof(&did, &pk, NOW, &sig, NOW).unwrap(), hex::decode(&pk).unwrap());
    }

    #[test]
    fn accepts_0x_and_uppercase_pubkey_spellings() {
        let (sk, did, pk) = agent(7);
        let sig = sign(&sk, &did, &pk, NOW);
        let spelled = format!("0x{}", pk.to_ascii_uppercase());
        assert!(verify_proof(&did, &spelled, NOW, &sig, NOW).is_ok());
    }

    #[test]
    fn rejects_a_did_that_is_not_the_hash_of_the_key() {
        let (sk, _did, pk) = agent(7);
        let (_, other_did, _) = agent(8);
        let sig = sign(&sk, &other_did, &pk, NOW);
        assert_eq!(verify_proof(&other_did, &pk, NOW, &sig, NOW), Err(ProofError::DidKeyMismatch));
    }

    #[test]
    fn rejects_a_signature_from_a_different_key() {
        let (_, did, pk) = agent(7);
        let (attacker, _, _) = agent(9);
        let sig = sign(&attacker, &did, &pk, NOW);
        assert_eq!(verify_proof(&did, &pk, NOW, &sig, NOW), Err(ProofError::BadSignature));
    }

    #[test]
    fn rejects_a_signature_over_a_different_domain() {
        let (sk, did, pk) = agent(7);
        let foreign = canonical_json_bytes(&json!({
            "did": did, "domain": "integrity.telemetry.v1",
            "ed25519_pubkey_hex": pk, "timestamp": NOW,
        }));
        let sig = hex::encode(sk.sign(&foreign).to_bytes());
        assert_eq!(verify_proof(&did, &pk, NOW, &sig, NOW), Err(ProofError::BadSignature));
    }

    #[test]
    fn rejects_a_signature_bound_to_another_timestamp() {
        let (sk, did, pk) = agent(7);
        let sig = sign(&sk, &did, &pk, NOW - 10);
        assert_eq!(verify_proof(&did, &pk, NOW, &sig, NOW), Err(ProofError::BadSignature));
    }

    #[test]
    fn freshness_window_is_inclusive_and_symmetric() {
        let (sk, did, pk) = agent(7);
        for ts in [NOW - MAX_SKEW_SECS, NOW + MAX_SKEW_SECS] {
            assert!(verify_proof(&did, &pk, ts, &sign(&sk, &did, &pk, ts), NOW).is_ok());
        }
        for ts in [NOW - MAX_SKEW_SECS - 1, NOW + MAX_SKEW_SECS + 1] {
            let sig = sign(&sk, &did, &pk, ts);
            assert_eq!(verify_proof(&did, &pk, ts, &sig, NOW), Err(ProofError::Stale));
        }
    }

    #[test]
    fn rejects_malformed_inputs_with_specific_errors() {
        let (sk, did, pk) = agent(7);
        let sig = sign(&sk, &did, &pk, NOW);
        assert_eq!(verify_proof("did:web:x", &pk, NOW, &sig, NOW), Err(ProofError::MalformedDid));
        let upper = did.to_ascii_uppercase().replacen("DID:INTEGRITY:", DID_PREFIX, 1);
        assert_eq!(verify_proof(&upper, &pk, NOW, &sig, NOW), Err(ProofError::MalformedDid));
        assert_eq!(verify_proof(&did, "abcd", NOW, &sig, NOW), Err(ProofError::MalformedPubkey));
        assert_eq!(verify_proof(&did, &pk, NOW, "zz", NOW), Err(ProofError::MalformedSignature));
    }

    #[test]
    fn signing_message_golden_vector() {
        let (_, did, pk) = agent(7);
        let msg = String::from_utf8(signing_message(&did, &format!("0x{}", pk.to_uppercase()), NOW)).unwrap();
        assert_eq!(msg, format!(
            r#"{{"did":"{did}","domain":"integrity.agent.register.offchain.v1","ed25519_pubkey_hex":"{pk}","timestamp":1800000000}}"#
        ));
        // Pin the concrete key so the Python test can assert the same bytes.
        assert_eq!(pk, GOLDEN_PUBKEY_SEED7_HEX);
    }

    fn sign_claim(sk: &SigningKey, did: &str, handle: &str, pk_hex: &str, ts: i64) -> String {
        hex::encode(sk.sign(&xns_claim_signing_message(did, handle, pk_hex, ts)).to_bytes())
    }

    #[test]
    fn xns_claim_valid_proof_accepted() {
        let (sk, did, pk) = agent(7);
        let sig = sign_claim(&sk, &did, "atlas", &pk, NOW);
        assert!(verify_xns_claim_proof(&did, "atlas", &pk, NOW, &sig, NOW).is_ok());
    }

    #[test]
    fn xns_claim_rejects_wrong_signer() {
        let (_, did, pk) = agent(7);
        let (attacker, _, _) = agent(9);
        let sig = sign_claim(&attacker, &did, "atlas", &pk, NOW);
        assert_eq!(
            verify_xns_claim_proof(&did, "atlas", &pk, NOW, &sig, NOW),
            Err(ProofError::BadSignature)
        );
    }

    #[test]
    fn xns_claim_rejects_stale_timestamp() {
        let (sk, did, pk) = agent(7);
        let ts = NOW - MAX_SKEW_SECS - 1;
        let sig = sign_claim(&sk, &did, "atlas", &pk, ts);
        assert_eq!(
            verify_xns_claim_proof(&did, "atlas", &pk, ts, &sig, NOW),
            Err(ProofError::Stale)
        );
    }

    #[test]
    fn xns_claim_rejects_proof_for_a_different_handle() {
        let (sk, did, pk) = agent(7);
        let sig = sign_claim(&sk, &did, "atlas", &pk, NOW);
        assert_eq!(
            verify_xns_claim_proof(&did, "other", &pk, NOW, &sig, NOW),
            Err(ProofError::BadSignature)
        );
    }

    #[test]
    fn xns_claim_rejects_registration_proof_replay() {
        let (sk, did, pk) = agent(7);
        let sig = sign(&sk, &did, &pk, NOW);
        assert_eq!(
            verify_xns_claim_proof(&did, "atlas", &pk, NOW, &sig, NOW),
            Err(ProofError::BadSignature)
        );
    }

    #[test]
    fn xns_claim_subject_valid_proof_accepted() {
        let (sk, _, pk) = agent(7);
        let subject = "did:integrity:agent:aaaaaaaaaaaaaaaaaaaaaaaaaa";
        let sig = sign_claim(&sk, subject, "atlas", &pk, NOW);
        let raw = hex::decode(&pk).unwrap();
        assert!(verify_xns_claim_subject_proof(subject, "atlas", &raw, NOW, &sig, NOW).is_ok());
    }

    #[test]
    fn xns_claim_subject_rejects_wrong_signer() {
        let (_, _, pk) = agent(7);
        let (attacker, _, _) = agent(9);
        let subject = "did:integrity:agent:aaaaaaaaaaaaaaaaaaaaaaaaaa";
        let sig = sign_claim(&attacker, subject, "atlas", &pk, NOW);
        let raw = hex::decode(&pk).unwrap();
        assert_eq!(
            verify_xns_claim_subject_proof(subject, "atlas", &raw, NOW, &sig, NOW),
            Err(ProofError::BadSignature)
        );
    }

    #[test]
    fn xns_claim_signing_message_golden_vector() {
        let (_, did, pk) = agent(7);
        let msg =
            String::from_utf8(xns_claim_signing_message(&did, "atlas", &pk, NOW)).unwrap();
        assert_eq!(msg, format!(
            r#"{{"agent_id":"{did}","domain":"integrity.xns.claim.v1","ed25519_pubkey_hex":"{pk}","handle":"atlas","timestamp":1800000000}}"#
        ));
    }

    #[test]
    fn verifies_python_modular_pqc_and_hybrid_offchain_registration_vectors() {
        let doc: serde_json::Value =
            serde_json::from_str(include_str!("../tests/fixtures/modular_crypto_vectors.json")).unwrap();
        for (suite_name, entry) in doc["suites"].as_object().unwrap() {
            let did = entry["did"].as_str().unwrap();
            let mb = entry["public_key_multibase"].as_str().unwrap();
            let ts = entry["offchain_reg_timestamp"].as_i64().unwrap();
            let sig = entry["offchain_reg_signature_hex"].as_str().unwrap();
            let stored = verify_modular_proof(did, mb, ts, sig, ts).unwrap_or_else(|e| {
                panic!("modular offchain registration failed for {suite_name}: {e:?}")
            });
            if suite_name == "ed25519" {
                assert_eq!(stored.len(), 32);
            } else {
                assert!(stored.len() > 34);
            }
            // Mismatched DID must fail with DidKeyMismatch
            let wrong_did = format!("{DID_PREFIX}{}", "0".repeat(64));
            assert_eq!(verify_modular_proof(&wrong_did, mb, ts, sig, ts), Err(ProofError::DidKeyMismatch));
        }
    }
}
