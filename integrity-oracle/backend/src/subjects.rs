//! Identity v2 subject routes: challenge, register, resolve, rotate.
//!
//! Port of the Python oracle's `handlers/subjects.py` + `subjects.py` and the SDK
//! primitives in `integrity_sdk/identity/` (envelope, document, registration, keys,
//! subject). The Rust oracle is canonical and deployed; the Python oracle must be
//! identical, so this module deliberately mirrors the Python semantics — including
//! check ordering and error messages — rather than inventing a second dialect.
//! Schema: `migrations/0028_subjects.sql` (`subjects`, `subject_nonces`).
//!
//! Four routes, no registrar, no gas:
//!
//!   POST /v1/subject/challenge        issue a single-use nonce for one audience
//!   POST /v1/subject/register         accept a signed identity.register envelope
//!   GET  /v1/subject/{subject}        resolve a subject to its key document
//!   POST /v1/subject/{subject}/rotate apply a signed identity.rotate envelope
//!
//! Ordering in register/rotate is deliberate and shared with Python: verify the
//! envelope (signature, time window, key policy, body binding) first, then consume
//! the nonce, then persist. An invalid envelope must never burn a nonce, or an
//! unauthenticated caller could deny service to a legitimate registration by
//! guessing its nonce. (Python's rotate originally consumed the nonce *after*
//! persisting, so a rotation with an unknown nonce mutated the document and then
//! returned 409; both implementations now consume before persisting.)

use std::collections::BTreeMap;
use std::time::{SystemTime, UNIX_EPOCH};

use axum::extract::{Path, State};
use axum::http::StatusCode;
use axum::Json;
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

use crate::crypto::canonical_json_bytes;
use crate::crypto::suites::{decode_multibase_pubkey, verify_raw};
use crate::db;
use crate::error::AppError;
use crate::AppState;

pub const REGISTER_TYPE: &str = "identity.register";
pub const REGISTER_AUDIENCE: &str = "integrity:oracle:register";
pub const ROTATE_AUDIENCE: &str = "integrity:identity-document";
const ENVELOPE_VERSION: &str = "integrity.identity.envelope.v2";
const ENVELOPE_DOMAIN: &[u8] = b"integrity.identity.envelope.v2\x00";
const DOCUMENT_VERSION: &str = "integrity.identity.document.v2";
const DEFAULT_SUITE_ID: &str = "ed25519";
const CHALLENGE_TTL_SECS: i64 = 120;
const MAX_SKEW_SECS: i64 = 120;

// ---------------------------------------------------------------------------
// Key records (port of integrity_sdk/identity/keys.py)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum KeyRole {
    Subject,
    Authorize,
    Telemetry,
    Device,
}

impl KeyRole {
    fn parse(raw: &str) -> Option<Self> {
        match raw {
            "subject" => Some(Self::Subject),
            "authorize" => Some(Self::Authorize),
            "telemetry" => Some(Self::Telemetry),
            "device" => Some(Self::Device),
            _ => None,
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            Self::Subject => "subject",
            Self::Authorize => "authorize",
            Self::Telemetry => "telemetry",
            Self::Device => "device",
        }
    }

    /// Envelope types this role may sign (`ROLE_PURPOSES` in keys.py).
    fn permits(self, envelope_type: &str) -> bool {
        match self {
            Self::Subject => matches!(envelope_type, "identity.register" | "identity.rotate"),
            Self::Authorize => envelope_type == "action.authorize",
            Self::Telemetry => envelope_type == "telemetry.span",
            Self::Device => envelope_type == "device.attest",
        }
    }
}

const ENVELOPE_TYPES: [&str; 5] = [
    "identity.register",
    "identity.rotate",
    "action.authorize",
    "telemetry.span",
    "device.attest",
];

#[derive(Debug, Clone)]
struct KeyRecord {
    kid: String,
    role: KeyRole,
    public_key_multibase: String,
    suite: String,
    valid_from: i64,
    valid_until: Option<i64>,
    revoked_at: Option<i64>,
    revocation_reason: Option<String>,
}

/// Python `int(x)` coercion for JSON values: ints pass, floats truncate, numeric
/// strings parse. Anything else is malformed.
fn int_coerce(value: &Value) -> Option<i64> {
    match value {
        Value::Number(n) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)),
        Value::String(s) => s.trim().parse::<i64>().ok(),
        Value::Bool(b) => Some(i64::from(*b)),
        _ => None,
    }
}

impl KeyRecord {
    fn from_dict(data: &Value) -> Result<Self, String> {
        let obj = data
            .as_object()
            .ok_or_else(|| "key record must be an object".to_string())?;
        let role_raw = obj
            .get("role")
            .ok_or_else(|| "key record is missing 'role'".to_string())?;
        let role = role_raw
            .as_str()
            .and_then(KeyRole::parse)
            .ok_or_else(|| format!("unknown key role {}", python_repr(role_raw)))?;
        let kid = obj
            .get("kid")
            .and_then(Value::as_str)
            .ok_or_else(|| "key id must be a non-empty string".to_string())?
            .to_string();
        if kid.is_empty() {
            return Err("key id must be a non-empty string".to_string());
        }
        let public_key_multibase = obj
            .get("public_key_multibase")
            .and_then(Value::as_str)
            .ok_or_else(|| format!("key {kid}: public key does not decode: missing"))?
            .to_string();
        // Reject a record whose public key does not decode under its declared suite.
        // Mirrors keys.py, including its quirk: the declared-vs-encoded suite check
        // is skipped when the declared suite is the default (ed25519); verification
        // always dispatches on the multicodec prefix actually encoded in the key.
        let (decoded_suite, _, _) = decode_multibase_pubkey(&public_key_multibase)
            .map_err(|e| format!("key {kid}: public key does not decode: {e}"))?;
        let suite = obj
            .get("suite")
            .and_then(Value::as_str)
            .unwrap_or(DEFAULT_SUITE_ID)
            .to_string();
        if suite != DEFAULT_SUITE_ID && decoded_suite.suite_id() != suite {
            return Err(format!(
                "key {kid}: declared suite '{suite}' disagrees with the \
                 multicodec-encoded suite '{}'",
                decoded_suite.suite_id()
            ));
        }
        let valid_from = match obj.get("valid_from") {
            None => 0,
            Some(v) => {
                int_coerce(v).ok_or_else(|| format!("key {kid}: valid_from must be an integer"))?
            }
        };
        let valid_until = match obj.get("valid_until") {
            None | Some(Value::Null) => None,
            Some(v) => Some(
                int_coerce(v)
                    .ok_or_else(|| format!("key {kid}: valid_until must be an integer"))?,
            ),
        };
        let revoked_at = match obj.get("revoked_at") {
            None | Some(Value::Null) => None,
            Some(v) => Some(
                int_coerce(v).ok_or_else(|| format!("key {kid}: revoked_at must be an integer"))?,
            ),
        };
        if let Some(until) = valid_until {
            if until <= valid_from {
                return Err(format!("key {kid}: valid_until must be after valid_from"));
            }
        }
        Ok(Self {
            kid,
            role,
            public_key_multibase,
            suite,
            valid_from,
            valid_until,
            revoked_at,
            revocation_reason: obj
                .get("revocation_reason")
                .and_then(Value::as_str)
                .map(str::to_string),
        })
    }

    fn valid_at(&self, when: i64) -> bool {
        if when < self.valid_from {
            return false;
        }
        if let Some(revoked) = self.revoked_at {
            if when >= revoked {
                return false;
            }
        }
        if let Some(until) = self.valid_until {
            if when > until {
                return false;
            }
        }
        true
    }

    fn to_dict(&self) -> Value {
        let mut out = Map::new();
        out.insert("kid".into(), json!(self.kid));
        out.insert("role".into(), json!(self.role.as_str()));
        out.insert(
            "public_key_multibase".into(),
            json!(self.public_key_multibase),
        );
        out.insert("suite".into(), json!(self.suite));
        out.insert("valid_from".into(), json!(self.valid_from));
        if let Some(until) = self.valid_until {
            out.insert("valid_until".into(), json!(until));
        }
        if let Some(revoked) = self.revoked_at {
            out.insert("revoked_at".into(), json!(revoked));
        }
        if let Some(reason) = &self.revocation_reason {
            out.insert("revocation_reason".into(), json!(reason));
        }
        Value::Object(out)
    }
}

/// Rough equivalent of Python `repr()` for the values that appear in error
/// messages (strings get single quotes, everything else its JSON form).
fn python_repr(value: &Value) -> String {
    match value {
        Value::String(s) => format!("'{s}'"),
        Value::Null => "None".to_string(),
        other => other.to_string(),
    }
}

/// `did:integrity:agent:<26 lowercase base32 chars>` (subject.py `is_subject`).
fn is_subject(did: &str) -> bool {
    let Some(body) = did.strip_prefix("did:integrity:agent:") else {
        return false;
    };
    body.len() == 26
        && body
            .chars()
            .all(|c| c.is_ascii_lowercase() || ('2'..='7').contains(&c))
}

// ---------------------------------------------------------------------------
// Identity document (port of integrity_sdk/identity/document.py)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
struct IdentityDocument {
    subject: String,
    created_at: i64,
    updated_at: i64,
    keys: BTreeMap<String, KeyRecord>,
    aliases: Vec<String>,
    predecessors: Vec<String>,
    version: i64,
}

fn string_list(value: Option<&Value>) -> Vec<String> {
    match value {
        Some(Value::Array(items)) => items
            .iter()
            .filter_map(|v| v.as_str().map(str::to_string))
            .collect(),
        _ => Vec::new(),
    }
}

impl IdentityDocument {
    fn to_dict(&self) -> Value {
        json!({
            "doc_version": DOCUMENT_VERSION,
            "subject": self.subject,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "keys": self.keys.values().map(KeyRecord::to_dict).collect::<Vec<_>>(),
            "aliases": self.aliases,
            "predecessors": self.predecessors,
        })
    }

    fn from_dict(data: &Value) -> Result<Self, String> {
        let obj = data
            .as_object()
            .ok_or_else(|| "document must be an object".to_string())?;
        if obj.get("doc_version").and_then(Value::as_str) != Some(DOCUMENT_VERSION) {
            return Err(format!(
                "unsupported document version {}",
                python_repr(obj.get("doc_version").unwrap_or(&Value::Null))
            ));
        }
        let raw_keys = obj
            .get("keys")
            .and_then(Value::as_array)
            .ok_or_else(|| "document keys are malformed: 'keys'".to_string())?;
        let mut keys = BTreeMap::new();
        for item in raw_keys {
            let record = KeyRecord::from_dict(item)
                .map_err(|e| format!("document keys are malformed: {e}"))?;
            keys.insert(record.kid.clone(), record);
        }
        let doc = Self {
            subject: obj
                .get("subject")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            created_at: obj.get("created_at").and_then(int_coerce).unwrap_or(0),
            updated_at: obj.get("updated_at").and_then(int_coerce).unwrap_or(0),
            keys,
            aliases: string_list(obj.get("aliases")),
            predecessors: string_list(obj.get("predecessors")),
            version: obj.get("version").and_then(int_coerce).unwrap_or(1),
        };
        doc.validate()?;
        Ok(doc)
    }

    fn digest(&self) -> String {
        sha256_hex(&self.to_dict())
    }

    fn validate(&self) -> Result<(), String> {
        if !is_subject(&self.subject) {
            return Err(format!(
                "document subject '{}' is not a v2 subject identifier",
                self.subject
            ));
        }
        if self.keys.is_empty() {
            return Err("document must carry at least one key".to_string());
        }
        if !self.keys.values().any(|k| k.role == KeyRole::Subject) {
            return Err("document must carry at least one subject-role key".to_string());
        }
        if self.version < 1 {
            return Err("document version must be >= 1".to_string());
        }
        if self.updated_at < self.created_at {
            return Err("updated_at precedes created_at".to_string());
        }
        let mut seen = Vec::new();
        for alias in &self.aliases {
            if seen.contains(alias) {
                return Err(format!("duplicate alias '{alias}'"));
            }
            seen.push(alias.clone());
        }
        Ok(())
    }

    /// Verify a rotation envelope and return the next document. Nonce consumption
    /// is the caller's job (atomic, in the database), exactly as in Python.
    fn apply_update(&self, envelope: &Value, now: i64) -> Result<Self, String> {
        let verified = verify_envelope(
            envelope,
            &self.keys,
            &self.subject,
            ROTATE_AUDIENCE,
            3600,
            now,
        )?;
        let body = &verified.body;
        if body.get("prev_digest").and_then(Value::as_str) != Some(self.digest().as_str()) {
            return Err(
                "rotation names a different document digest; refusing to apply it to this state"
                    .to_string(),
            );
        }
        let stamp = verified.verified_at;
        let mut keys = self.keys.clone();
        if let Some(add) = body.get("add").and_then(Value::as_array) {
            for raw in add {
                let record = KeyRecord::from_dict(raw)?;
                if keys.contains_key(&record.kid) {
                    return Err(format!(
                        "rotation adds key '{}', which already exists",
                        record.kid
                    ));
                }
                keys.insert(record.kid.clone(), record);
            }
        }
        if let Some(revoke) = body.get("revoke").and_then(Value::as_array) {
            for raw in revoke {
                let kid = raw.as_str().unwrap_or_default();
                let existing = keys
                    .get(kid)
                    .or_else(|| keys.get(kid.trim_start_matches('#')))
                    .cloned()
                    .ok_or_else(|| format!("rotation revokes unknown key '{kid}'"))?;
                keys.insert(
                    existing.kid.clone(),
                    KeyRecord {
                        revoked_at: Some(stamp),
                        revocation_reason: Some("rotated".to_string()),
                        ..existing
                    },
                );
            }
        }
        let remaining = keys
            .values()
            .any(|k| k.role == KeyRole::Subject && k.valid_at(stamp + 1));
        if !remaining {
            return Err(
                "rotation would leave the subject with no valid subject-role key; \
                 recovery is a separate authorized operation"
                    .to_string(),
            );
        }
        let mut aliases = self.aliases.clone();
        for alias in string_list(body.get("add_aliases")) {
            if !aliases.contains(&alias) {
                aliases.push(alias);
            }
        }
        let doc = Self {
            subject: self.subject.clone(),
            created_at: self.created_at,
            updated_at: stamp,
            keys,
            aliases,
            predecessors: self.predecessors.clone(),
            version: self.version + 1,
        };
        doc.validate()?;
        Ok(doc)
    }
}

// ---------------------------------------------------------------------------
// Signed envelopes (port of integrity_sdk/identity/envelope.py verify_envelope)
// ---------------------------------------------------------------------------

struct VerifiedEnvelope {
    body: Value,
    verified_at: i64,
}

/// SDK `sha256_hex`: `sha256:<hex>` over the JCS canonical bytes. The prefix is
/// part of the wire format (`body_hash`, `document_digest`, `prev_digest`).
fn sha256_hex(value: &Value) -> String {
    format!(
        "sha256:{}",
        hex::encode(Sha256::digest(canonical_json_bytes(value)))
    )
}

fn verify_envelope(
    envelope: &Value,
    keys: &BTreeMap<String, KeyRecord>,
    subject: &str,
    audience: &str,
    max_lifetime_secs: i64,
    now: i64,
) -> Result<VerifiedEnvelope, String> {
    let obj = envelope
        .as_object()
        .ok_or_else(|| "envelope must be an object".to_string())?;
    const REQUIRED: [&str; 11] = [
        "v",
        "typ",
        "sub",
        "kid",
        "aud",
        "nonce",
        "iat",
        "exp",
        "body",
        "body_hash",
        "sig",
    ];
    let missing: Vec<&str> = REQUIRED
        .iter()
        .filter(|name| !obj.contains_key(**name))
        .copied()
        .collect();
    if !missing.is_empty() {
        return Err(format!("envelope missing fields: {}", missing.join(", ")));
    }
    if obj["v"].as_str() != Some(ENVELOPE_VERSION) {
        return Err(format!(
            "unsupported envelope version {}",
            python_repr(&obj["v"])
        ));
    }
    let typ = obj["typ"].as_str().unwrap_or_default();
    if !ENVELOPE_TYPES.contains(&typ) {
        return Err(format!(
            "unknown envelope type {}",
            python_repr(&obj["typ"])
        ));
    }
    let body = &obj["body"];
    if !body.is_object() {
        return Err("envelope body must be an object".to_string());
    }
    let recomputed = sha256_hex(body);
    if obj["body_hash"].as_str() != Some(recomputed.as_str()) {
        return Err(format!(
            "body_hash {} does not match body ({recomputed})",
            python_repr(&obj["body_hash"])
        ));
    }
    if obj["sub"].as_str() != Some(subject) {
        return Err(format!(
            "envelope subject {} is not '{subject}'",
            python_repr(&obj["sub"])
        ));
    }
    if obj["aud"].as_str() != Some(audience) {
        return Err(format!(
            "envelope audience {} is not '{audience}'",
            python_repr(&obj["aud"])
        ));
    }
    let kid = obj["kid"].as_str().unwrap_or_default();
    let record = keys
        .get(kid)
        .or_else(|| keys.get(kid.trim_start_matches('#')))
        .ok_or_else(|| format!("subject '{subject}' has no key '{kid}'"))?;
    if !record.role.permits(typ) {
        return Err(format!(
            "key '{kid}' has role '{}', which may not sign '{typ}'",
            record.role.as_str()
        ));
    }
    let issued_at =
        int_coerce(&obj["iat"]).ok_or_else(|| "iat and exp must be integers".to_string())?;
    let expires_at =
        int_coerce(&obj["exp"]).ok_or_else(|| "iat and exp must be integers".to_string())?;
    if expires_at <= issued_at {
        return Err("exp must be after iat".to_string());
    }
    if expires_at - issued_at > max_lifetime_secs {
        return Err(format!(
            "envelope lifetime {}s exceeds {max_lifetime_secs}s",
            expires_at - issued_at
        ));
    }
    if issued_at - now > MAX_SKEW_SECS {
        return Err(format!(
            "envelope is dated {}s in the future",
            issued_at - now
        ));
    }
    if now - issued_at > max_lifetime_secs + MAX_SKEW_SECS {
        return Err(format!("envelope issued {}s ago", now - issued_at));
    }
    if now > expires_at + MAX_SKEW_SECS {
        return Err(format!("envelope expired {}s ago", now - expires_at));
    }
    if !record.valid_at(issued_at) {
        return Err(format!(
            "key '{kid}' was not valid at signing time {issued_at} \
             (valid_from={}, valid_until={}, revoked_at={})",
            record.valid_from,
            record
                .valid_until
                .map(|v| v.to_string())
                .unwrap_or_else(|| "None".into()),
            record
                .revoked_at
                .map(|v| v.to_string())
                .unwrap_or_else(|| "None".into()),
        ));
    }
    // Signature covers every required field except `sig`; extra envelope fields
    // are ignored, exactly as in Python.
    let mut fields = Map::new();
    for name in REQUIRED.iter().filter(|name| **name != "sig") {
        fields.insert((*name).to_string(), obj[*name].clone());
    }
    let mut signing_input = ENVELOPE_DOMAIN.to_vec();
    signing_input.extend_from_slice(&canonical_json_bytes(&Value::Object(fields)));
    let signature = obj["sig"]
        .as_str()
        .and_then(|s| hex::decode(s).ok())
        .ok_or_else(|| "signature is not hex".to_string())?;
    let verified = decode_multibase_pubkey(&record.public_key_multibase)
        .and_then(|(suite, _, raw)| verify_raw(suite, &raw, &signing_input, &signature))
        .unwrap_or(false);
    if !verified {
        return Err(format!("signature does not verify under key '{kid}'"));
    }
    Ok(VerifiedEnvelope {
        body: body.clone(),
        verified_at: now,
    })
}

// ---------------------------------------------------------------------------
// Registration (port of integrity_sdk/identity/registration.py verify_registration)
// ---------------------------------------------------------------------------

#[derive(Debug)]
struct RegistrationResult {
    document: IdentityDocument,
    guardian: Option<String>,
    memory_root: String,
    memory_epoch: i64,
}

fn verify_registration(envelope: &Value, now: i64) -> Result<RegistrationResult, String> {
    let obj = envelope
        .as_object()
        .ok_or_else(|| "envelope must be an object".to_string())?;
    if obj.get("typ").and_then(Value::as_str) != Some(REGISTER_TYPE) {
        return Err(format!(
            "expected envelope type '{REGISTER_TYPE}', got {}",
            python_repr(obj.get("typ").unwrap_or(&Value::Null))
        ));
    }
    let body = obj
        .get("body")
        .filter(|b| b.is_object())
        .ok_or_else(|| "registration body must be an object".to_string())?;
    let subject = body
        .get("subject")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if !is_subject(subject) {
        return Err(format!(
            "registration body subject {} is not a v2 subject identifier",
            python_repr(body.get("subject").unwrap_or(&Value::Null))
        ));
    }
    if obj.get("sub").and_then(Value::as_str) != Some(subject) {
        return Err("envelope subject and body subject disagree".to_string());
    }
    let raw_keys = body
        .get("keys")
        .and_then(Value::as_array)
        .filter(|k| !k.is_empty())
        .ok_or_else(|| "registration body must carry a non-empty key list".to_string())?;
    let mut keys = BTreeMap::new();
    for item in raw_keys {
        let record = KeyRecord::from_dict(item)
            .map_err(|e| format!("registration keys are malformed: {e}"))?;
        keys.insert(record.kid.clone(), record);
    }
    if !keys.values().any(|k| k.role == KeyRole::Subject) {
        return Err("registration must carry at least one subject-role key".to_string());
    }
    let memory_root = body
        .get("memory_root")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_lowercase();
    if memory_root.len() != 64
        || !memory_root
            .chars()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
    {
        return Err("memory_root must be 32 bytes of lowercase hex".to_string());
    }
    if memory_root.chars().all(|c| c == '0') {
        return Err(
            "memory_root is zero: a subject with no committed memory cannot register".to_string(),
        );
    }
    let memory_epoch = match body.get("memory_epoch") {
        None => 1,
        Some(v) => int_coerce(v).ok_or_else(|| "memory_epoch must be an integer".to_string())?,
    };
    if memory_epoch < 1 {
        return Err("memory_epoch must be >= 1".to_string());
    }
    let guardian = match body.get("guardian") {
        None | Some(Value::Null) => None,
        Some(Value::String(g)) if g.starts_with("did:integrity:") => Some(g.clone()),
        Some(_) => return Err("guardian must be an Integrity DID or null".to_string()),
    };
    let iat = obj.get("iat").and_then(int_coerce).unwrap_or(0);
    let document = IdentityDocument {
        subject: subject.to_string(),
        created_at: iat,
        updated_at: iat,
        keys,
        aliases: string_list(body.get("aliases")),
        predecessors: Vec::new(),
        version: 1,
    };
    document.validate()?;
    verify_envelope(
        envelope,
        &document.keys,
        subject,
        REGISTER_AUDIENCE,
        600,
        now,
    )?;
    Ok(RegistrationResult {
        document,
        guardian,
        memory_root,
        memory_epoch,
    })
}

// ---------------------------------------------------------------------------
// Persistence (same SQL as Python's PostgresSubjectStore)
// ---------------------------------------------------------------------------

#[derive(Debug, Serialize)]
pub struct SubjectResponse {
    subject: String,
    version: i64,
    guardian: Option<String>,
    memory_root: String,
    memory_epoch: i64,
    document: Value,
}

type SubjectRow = (String, Value, i32, Option<String>, String, i32);

fn row_to_response(row: SubjectRow) -> SubjectResponse {
    SubjectResponse {
        subject: row.0,
        document: row.1,
        version: i64::from(row.2),
        guardian: row.3,
        memory_root: row.4,
        memory_epoch: i64::from(row.5),
    }
}

async fn get_subject(
    pool: &sqlx::PgPool,
    subject: &str,
) -> Result<Option<SubjectResponse>, AppError> {
    let row: Option<SubjectRow> = sqlx::query_as(
        "SELECT subject, document, version, guardian, memory_root, memory_epoch \
         FROM subjects WHERE subject = $1",
    )
    .bind(subject)
    .fetch_optional(pool)
    .await?;
    Ok(row.map(row_to_response))
}

/// First currently-valid raw Ed25519 public key for `role` in a subject
/// document, if any. Non-Ed25519 suite keys are skipped: the legacy `agents`
/// row that mirrors subjects for telemetry verification stores raw Ed25519 only.
fn first_valid_role_raw_pubkey(
    document: &IdentityDocument,
    role: KeyRole,
    now: i64,
) -> Option<Vec<u8>> {
    document
        .keys
        .values()
        .filter(|k| k.role == role && k.valid_at(now))
        .find_map(|k| {
            let (_, _, raw) = decode_multibase_pubkey(&k.public_key_multibase).ok()?;
            if raw.len() == 32 { Some(raw) } else { None }
        })
}

/// Resolve a subject's current raw public key for `role` from its stored
/// document (used by the XNS claim subject path in handlers.rs).
pub(crate) async fn subject_role_pubkey(
    pool: &sqlx::PgPool,
    subject: &str,
    role: KeyRole,
    now: i64,
) -> Result<Option<Vec<u8>>, AppError> {
    let Some(resp) = get_subject(pool, subject).await? else {
        return Ok(None);
    };
    let document =
        IdentityDocument::from_dict(&resp.document).map_err(AppError::ProofRejected)?;
    Ok(first_valid_role_raw_pubkey(&document, role, now))
}

/// Mirror the subject's telemetry key into the legacy `agents` row so the
/// stock telemetry ingest path (signature + nonce against `agents`) works for
/// subjects unchanged. Best-effort: the subject registration itself has
/// already succeeded by the time this runs on the create path.
async fn dual_write_telemetry_agent(pool: &sqlx::PgPool, subject: &str, document: &IdentityDocument) {
    let Some(raw) = first_valid_role_raw_pubkey(document, KeyRole::Telemetry, now_secs()) else {
        return;
    };
    if let Err(e) =
        db::register_agent_offchain(pool, subject, &raw, Some(&document.to_dict()), None).await
    {
        tracing::warn!(subject, error = ?e, "subject telemetry dual-write to agents row failed");
    }
}

/// Keep the mirrored agents row's telemetry key in step after a rotation:
/// update when the row exists, insert when it does not, clear when the
/// document no longer has a valid telemetry key.
async fn sync_telemetry_agent_pubkey(
    pool: &sqlx::PgPool,
    subject: &str,
    document: &IdentityDocument,
) {
    match first_valid_role_raw_pubkey(document, KeyRole::Telemetry, now_secs()) {
        Some(raw) => {
            let updated = sqlx::query("UPDATE agents SET ed25519_pubkey = $2 WHERE id = $1")
                .bind(subject)
                .bind(&raw)
                .execute(pool)
                .await;
            match updated {
                Ok(r) if r.rows_affected() == 0 => {
                    dual_write_telemetry_agent(pool, subject, document).await;
                }
                Ok(_) => {}
                Err(e) => {
                    tracing::warn!(subject, error = ?e, "subject telemetry pubkey sync failed");
                }
            }
        }
        None => {
            if let Err(e) = sqlx::query("UPDATE agents SET ed25519_pubkey = NULL WHERE id = $1")
                .bind(subject)
                .execute(pool)
                .await
            {
                tracing::warn!(subject, error = ?e, "subject telemetry pubkey clear failed");
            }
        }
    }
}

async fn consume_nonce(
    pool: &sqlx::PgPool,
    nonce: &str,
    subject: &str,
    audience: &str,
) -> Result<bool, AppError> {
    // Atomic single-use: the DELETE is the reservation.
    let result = sqlx::query(
        "DELETE FROM subject_nonces WHERE nonce = $1 AND audience = $2 \
         AND ($3::text IS NULL OR subject IS NULL OR subject = $3::text) \
         AND expires_at > now()",
    )
    .bind(nonce)
    .bind(audience)
    .bind(subject)
    .execute(pool)
    .await?;
    Ok(result.rows_affected() == 1)
}

fn now_secs() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn new_nonce() -> String {
    // secrets.token_urlsafe(32): 32 random bytes, base64url without padding.
    use base64::Engine;
    // Two v4 UUIDs = 244 bits of OS randomness (uuid's v4 feature is already a
    // direct dependency; this avoids adding a rand dependency for one nonce).
    let mut bytes = [0u8; 32];
    bytes[..16].copy_from_slice(uuid::Uuid::new_v4().as_bytes());
    bytes[16..].copy_from_slice(uuid::Uuid::new_v4().as_bytes());
    base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(bytes)
}

// ---------------------------------------------------------------------------
// Handlers
// ---------------------------------------------------------------------------

#[derive(Debug, Deserialize)]
pub struct ChallengeRequest {
    #[serde(default)]
    subject: Option<String>,
    #[serde(default = "default_audience")]
    audience: String,
    #[serde(default = "default_ttl")]
    ttl_secs: i64,
}

fn default_audience() -> String {
    REGISTER_AUDIENCE.to_string()
}

fn default_ttl() -> i64 {
    CHALLENGE_TTL_SECS
}

#[derive(Debug, Serialize)]
pub struct ChallengeResponse {
    nonce: String,
    audience: String,
    issued_at: i64,
    expires_at: i64,
}

#[derive(Debug, Deserialize)]
pub struct EnvelopeRequest {
    envelope: Value,
}

/// Issue a single-use nonce. The Oracle creates it, so it is the only thing that
/// can spend it.
pub async fn issue_challenge(
    State(state): State<AppState>,
    Json(req): Json<ChallengeRequest>,
) -> Result<Json<ChallengeResponse>, AppError> {
    if req.audience.is_empty() {
        return Err(AppError::BadRequest("audience is required".to_string()));
    }
    if req.ttl_secs <= 0 || req.ttl_secs > 600 {
        return Err(AppError::BadRequest(
            "ttl_secs must be between 1 and 600".to_string(),
        ));
    }
    let issued_at = now_secs();
    let expires_at = issued_at + req.ttl_secs;
    let nonce = new_nonce();
    sqlx::query(
        "INSERT INTO subject_nonces (nonce, subject, audience, expires_at) \
         VALUES ($1, $2, $3, to_timestamp($4))",
    )
    .bind(&nonce)
    .bind(&req.subject)
    .bind(&req.audience)
    .bind(expires_at as f64)
    .execute(&state.pool)
    .await?;
    Ok(Json(ChallengeResponse {
        nonce,
        audience: req.audience,
        issued_at,
        expires_at,
    }))
}

/// Register a subject. Open to anyone whose agent can commit to its own memory.
pub async fn register_subject(
    State(state): State<AppState>,
    Json(req): Json<EnvelopeRequest>,
) -> Result<(StatusCode, Json<SubjectResponse>), AppError> {
    let result = verify_registration(&req.envelope, now_secs()).map_err(AppError::ProofRejected)?;
    let subject = result.document.subject.clone();
    let record = SubjectResponse {
        subject: subject.clone(),
        version: 1,
        guardian: result.guardian,
        memory_root: result.memory_root,
        memory_epoch: result.memory_epoch,
        document: result.document.to_dict(),
    };

    if let Some(existing) = get_subject(&state.pool, &subject).await? {
        if existing.document == record.document {
            // Idempotent re-registration of the identical document: no nonce spent.
            // (Re-)mirror the telemetry key into the legacy agents row so subjects
            // registered before this integration also gain a telemetry identity.
            if let Ok(doc) = IdentityDocument::from_dict(&existing.document) {
                dual_write_telemetry_agent(&state.pool, &subject, &doc).await;
            }
            return Ok((StatusCode::OK, Json(existing)));
        }
        return Err(AppError::IdentityConflict(format!(
            "subject {subject} is already registered with a different document; \
             use POST /v1/subject/{{subject}}/rotate to change keys"
        )));
    }

    // Consume the nonce before persisting (see module docs).
    let nonce = req.envelope["nonce"].as_str().unwrap_or_default();
    if !consume_nonce(&state.pool, nonce, &subject, REGISTER_AUDIENCE).await? {
        return Err(AppError::SubjectNonceReplay(
            "registration nonce is unknown, expired, issued for another audience, or already used"
                .to_string(),
        ));
    }

    let inserted = sqlx::query(
        "INSERT INTO subjects (subject, document, version, guardian, memory_root, memory_epoch) \
         VALUES ($1, $2::jsonb, $3, $4, $5, $6) ON CONFLICT (subject) DO NOTHING",
    )
    .bind(&record.subject)
    .bind(&record.document)
    .bind(record.version as i32)
    .bind(&record.guardian)
    .bind(&record.memory_root)
    .bind(record.memory_epoch as i32)
    .execute(&state.pool)
    .await?;
    if inserted.rows_affected() != 1 {
        return Err(AppError::IdentityConflict(format!(
            "subject {subject} was registered concurrently"
        )));
    }
    dual_write_telemetry_agent(&state.pool, &subject, &result.document).await;
    Ok((StatusCode::CREATED, Json(record)))
}

/// Resolve a subject identifier to its current key document.
pub async fn resolve_subject(
    State(state): State<AppState>,
    Path(subject): Path<String>,
) -> Result<Json<SubjectResponse>, AppError> {
    get_subject(&state.pool, &subject)
        .await?
        .map(Json)
        .ok_or(AppError::SubjectNotFound(subject))
}

/// Apply a signed key rotation, refusing stale updates and orphaned subjects.
pub async fn rotate_subject(
    State(state): State<AppState>,
    Path(subject): Path<String>,
    Json(req): Json<EnvelopeRequest>,
) -> Result<Json<SubjectResponse>, AppError> {
    let existing = get_subject(&state.pool, &subject)
        .await?
        .ok_or_else(|| AppError::SubjectNotFound(subject.clone()))?;
    let document =
        IdentityDocument::from_dict(&existing.document).map_err(AppError::ProofRejected)?;
    let rotated = document
        .apply_update(&req.envelope, now_secs())
        .map_err(AppError::ProofRejected)?;

    // Consume before persisting: a rotation naming an unknown/expired/replayed
    // nonce must leave the stored document untouched.
    let nonce = req.envelope["nonce"].as_str().unwrap_or_default();
    if !consume_nonce(&state.pool, nonce, &subject, ROTATE_AUDIENCE).await? {
        return Err(AppError::SubjectNonceReplay(
            "rotation nonce is unknown, expired, issued for another audience, or already used"
                .to_string(),
        ));
    }

    let record = SubjectResponse {
        subject: subject.clone(),
        version: rotated.version,
        guardian: existing.guardian,
        memory_root: existing.memory_root,
        memory_epoch: existing.memory_epoch,
        document: rotated.to_dict(),
    };
    let replaced = sqlx::query(
        "UPDATE subjects SET document = $2::jsonb, version = $3, guardian = $4, \
         memory_root = $5, memory_epoch = $6, updated_at = now() \
         WHERE subject = $1 AND version = $7",
    )
    .bind(&record.subject)
    .bind(&record.document)
    .bind(record.version as i32)
    .bind(&record.guardian)
    .bind(&record.memory_root)
    .bind(record.memory_epoch as i32)
    .bind(existing.version as i32)
    .execute(&state.pool)
    .await?;
    if replaced.rows_affected() != 1 {
        return Err(AppError::IdentityConflict(
            "subject changed while this rotation was being applied; retry with a fresh document"
                .to_string(),
        ));
    }
    sync_telemetry_agent_pubkey(&state.pool, &subject, &rotated).await;
    Ok(Json(record))
}

#[cfg(test)]
mod tests {
    use super::*;
    use ed25519_dalek::{Signer, SigningKey};

    const SUBJECT: &str = "did:integrity:agent:aaaaaaaaaaaaaaaaaaaaaaaaaa";
    const NOW: i64 = 1_800_000_000;

    fn key_record(kid: &str, role: &str, signing: &SigningKey) -> Value {
        let mut prefixed = vec![0xed, 0x01];
        prefixed.extend_from_slice(signing.verifying_key().as_bytes());
        json!({
            "kid": kid,
            "role": role,
            "public_key_multibase": format!("z{}", bs58::encode(prefixed).into_string()),
            "suite": "ed25519",
            "valid_from": NOW - 60,
        })
    }

    fn sign_envelope(
        typ: &str,
        kid: &str,
        signing: &SigningKey,
        audience: &str,
        nonce: &str,
        body: Value,
    ) -> Value {
        let fields = json!({
            "v": ENVELOPE_VERSION,
            "typ": typ,
            "sub": SUBJECT,
            "kid": kid,
            "aud": audience,
            "nonce": nonce,
            "iat": NOW,
            "exp": NOW + 120,
            "body": body,
            "body_hash": sha256_hex(&body),
        });
        let mut input = ENVELOPE_DOMAIN.to_vec();
        input.extend_from_slice(&canonical_json_bytes(&fields));
        let mut envelope = fields.as_object().unwrap().clone();
        envelope.insert(
            "sig".into(),
            json!(hex::encode(signing.sign(&input).to_bytes())),
        );
        Value::Object(envelope)
    }

    fn registration_envelope(signing: &SigningKey, memory_root: &str) -> Value {
        let keys = vec![
            key_record("subject-1", "subject", signing),
            key_record("auth-1", "authorize", &SigningKey::from_bytes(&[7u8; 32])),
            key_record(
                "telemetry-1",
                "telemetry",
                &SigningKey::from_bytes(&[8u8; 32]),
            ),
            key_record("device-1", "device", &SigningKey::from_bytes(&[9u8; 32])),
        ];
        sign_envelope(
            REGISTER_TYPE,
            "subject-1",
            signing,
            REGISTER_AUDIENCE,
            "test-nonce",
            json!({
                "subject": SUBJECT,
                "document_digest": "00".repeat(32),
                "keys": keys,
                "aliases": [],
                "guardian": null,
                "memory_root": memory_root,
                "memory_epoch": 1,
            }),
        )
    }

    #[test]
    fn subject_id_shape() {
        assert!(is_subject(SUBJECT));
        assert!(!is_subject("did:integrity:agent:short"));
        assert!(!is_subject(&format!("did:integrity:{}", "a".repeat(64))));
        assert!(!is_subject(
            "did:integrity:agent:AAAAAAAAAAAAAAAAAAAAAAAAAA"
        ));
    }

    #[test]
    fn registration_with_four_role_keys_verifies() {
        let signing = SigningKey::from_bytes(&[1u8; 32]);
        let envelope = registration_envelope(&signing, &"ab".repeat(32));
        let result = verify_registration(&envelope, NOW).unwrap();
        assert_eq!(result.document.subject, SUBJECT);
        assert_eq!(result.document.keys.len(), 4);
        assert_eq!(result.memory_root, "ab".repeat(32));
        assert_eq!(result.document.version, 1);
    }

    /// Cross-language vector: this exact envelope was produced by the Python SDK
    /// (`build_registration_envelope`, fixed seeds, iat=1800000000) — the same code
    /// `integrity init` signs with. If Rust cannot verify it, registration against
    /// the deployed oracle still 401s even though the route exists.
    #[test]
    fn python_sdk_registration_envelope_verifies() {
        let envelope: Value = serde_json::from_str(
            r#"{"v": "integrity.identity.envelope.v2", "typ": "identity.register", "sub": "did:integrity:agent:aaaaaaaaaaaaaaaaaaaaaaaaaa", "kid": "subject-1", "aud": "integrity:oracle:register", "nonce": "test-nonce", "iat": 1800000000, "exp": 1800000120, "body": {"subject": "did:integrity:agent:aaaaaaaaaaaaaaaaaaaaaaaaaa", "document_digest": "sha256:e0d852b3e941d6eb59cb41d144cfc8996edbfcd099b47397c3ae3eb4a9b3aaad", "keys": [{"kid": "auth-1", "role": "authorize", "public_key_multibase": "z6MkvDqGT54cXesYGvABpF1UapVNwjCqRcafi4Px6Thv5T3Z", "suite": "ed25519", "valid_from": 1799999940}, {"kid": "device-1", "role": "device", "public_key_multibase": "z6MkwVDfCg9LbbY6xjH3EZk8YSFQZujV5Y4y1ZWeER9tDiN3", "suite": "ed25519", "valid_from": 1799999940}, {"kid": "subject-1", "role": "subject", "public_key_multibase": "z6Mkon3Necd6NkkyfoGoHxid2znGc59LU3K7mubaRcFbLfLX", "suite": "ed25519", "valid_from": 1799999940}, {"kid": "telemetry-1", "role": "telemetry", "public_key_multibase": "z6Mkfmm57fsb6VL7zVusP8zeA9SYkCKdvUhby2G7Yh8vvQ1P", "suite": "ed25519", "valid_from": 1799999940}], "aliases": [], "guardian": null, "memory_root": "abababababababababababababababababababababababababababababababab", "memory_epoch": 1}, "body_hash": "sha256:332f236eca8a255b080a4a7b90dc1038f7e7aa1650d4f4f0b21ba4b840626e48", "sig": "0387f5b17d60e63dcec272dbe36e8d3082fb92f9b794f5d0efd8fd23237fc130fb32e221a8543f4d6b0e8ae547566d03cf950df47356dad033377f25ac96cc0d"}"#,
        )
        .unwrap();
        let result = verify_registration(&envelope, NOW).unwrap();
        assert_eq!(result.document.keys.len(), 4);
        // Document digest must match the Python SDK's, or rotation prev_digest
        // chains signed by the CLI would never apply here.
        assert_eq!(
            result.document.digest(),
            "sha256:e0d852b3e941d6eb59cb41d144cfc8996edbfcd099b47397c3ae3eb4a9b3aaad"
        );
    }

    #[test]
    fn registration_zero_memory_root_is_refused() {
        let signing = SigningKey::from_bytes(&[1u8; 32]);
        let envelope = registration_envelope(&signing, &"0".repeat(64));
        let err = verify_registration(&envelope, NOW).unwrap_err();
        assert!(err.contains("memory_root is zero"), "{err}");
    }

    #[test]
    fn registration_tampered_body_is_refused() {
        let signing = SigningKey::from_bytes(&[1u8; 32]);
        let mut envelope = registration_envelope(&signing, &"ab".repeat(32));
        envelope["body"]["memory_root"] = json!("cd".repeat(32));
        assert!(verify_registration(&envelope, NOW).is_err());
    }

    #[test]
    fn registration_wrong_audience_is_refused() {
        let signing = SigningKey::from_bytes(&[1u8; 32]);
        let mut envelope = registration_envelope(&signing, &"ab".repeat(32));
        envelope["aud"] = json!("integrity:somewhere-else");
        let err = verify_registration(&envelope, NOW).unwrap_err();
        assert!(err.contains("audience"), "{err}");
    }

    #[test]
    fn rotation_adds_key_and_bumps_version_then_stale_replay_fails() {
        let signing = SigningKey::from_bytes(&[1u8; 32]);
        let result =
            verify_registration(&registration_envelope(&signing, &"ab".repeat(32)), NOW).unwrap();
        let doc = result.document;
        let update = sign_envelope(
            "identity.rotate",
            "subject-1",
            &signing,
            ROTATE_AUDIENCE,
            "rotate-nonce",
            json!({
                "prev_digest": doc.digest(),
                "add": [key_record("auth-2", "authorize", &SigningKey::from_bytes(&[10u8; 32]))],
                "revoke": [],
                "add_aliases": [],
            }),
        );
        let rotated = doc.apply_update(&update, NOW).unwrap();
        assert_eq!(rotated.version, 2);
        assert!(rotated.keys.contains_key("auth-2"));
        // Same envelope against the moved-on document: prev_digest no longer matches.
        assert!(rotated.apply_update(&update, NOW).is_err());
    }

    #[test]
    fn rotation_revoking_last_subject_key_is_refused() {
        let signing = SigningKey::from_bytes(&[1u8; 32]);
        let doc = verify_registration(&registration_envelope(&signing, &"ab".repeat(32)), NOW)
            .unwrap()
            .document;
        let update = sign_envelope(
            "identity.rotate",
            "subject-1",
            &signing,
            ROTATE_AUDIENCE,
            "rotate-nonce",
            json!({
                "prev_digest": doc.digest(),
                "add": [],
                "revoke": ["subject-1"],
                "add_aliases": [],
            }),
        );
        let err = doc.apply_update(&update, NOW).unwrap_err();
        assert!(err.contains("no valid subject-role key"), "{err}");
    }
}
