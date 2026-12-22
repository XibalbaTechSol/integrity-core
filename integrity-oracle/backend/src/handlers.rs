//! Axum handlers. Business logic lives here; `routes.rs` only wires paths to these
//! functions. Every handler returns `Result<_, AppError>` (see `error.rs`) so status-code
//! mapping stays centralized.

use std::str::FromStr;

use alloy::primitives::{Address, U256};
use axum::Json;
use axum::extract::{Path, Query, State};
use chrono::{DateTime, Duration, Utc};
use serde::{Deserialize, Serialize};
use utoipa::{IntoParams, ToSchema};
use uuid::Uuid;
use sha2::{Digest, Sha256};
use sha3::{Digest as _, Keccak256};

use crate::AppState;
use crate::anchor_coverage::{self, AnchorCoverage};
use crate::chain::PrimitiveSet as ChainPrimitiveSet;
use crate::crypto::{self, AgentVerificationMethods};
use crate::db;
use crate::derive;
use crate::error::AppError;
use crate::merkle;
use crate::phi;
use crate::span_schema;

// ---------------------------------------------------------------------------------
// Shared wire types
// ---------------------------------------------------------------------------------

/// Wire shape for the 7-address PrimitiveSet (§6.1), matching
/// `integrity-dashboard/src/lib/api/types.ts`'s `PrimitiveSet` field-for-field (camelCase)
/// so the dashboard can deserialize this oracle's responses without a translation layer.
#[derive(Debug, Clone, Deserialize, Serialize, ToSchema)]
pub struct PrimitiveSetDto {
    pub sovereign_agent: String,
    pub state_anchor: String,
    pub reputation_registry: String,
    pub slasher: String,
    pub verifier_registry: String,
    pub compliance_gate: String,
    pub agent_profile: String,
}

impl PrimitiveSetDto {
    fn parse_addresses(&self) -> Result<ChainPrimitiveSet, AppError> {
        let parse = |label: &str, s: &str| -> Result<Address, AppError> {
            Address::from_str(s)
                .map_err(|e| AppError::BadRequest(format!("invalid {label} address '{s}': {e}")))
        };
        Ok(ChainPrimitiveSet {
            sovereign_agent: parse("sovereignAgent", &self.sovereign_agent)?,
            state_anchor: parse("stateAnchor", &self.state_anchor)?,
            reputation_registry: parse("reputationRegistry", &self.reputation_registry)?,
            slasher: parse("slasher", &self.slasher)?,
            verifier_registry: parse("verifierRegistry", &self.verifier_registry)?,
            compliance_gate: parse("complianceGate", &self.compliance_gate)?,
            agent_profile: parse("agentProfile", &self.agent_profile)?,
        })
    }
}

impl From<ChainPrimitiveSet> for PrimitiveSetDto {
    fn from(p: ChainPrimitiveSet) -> Self {
        Self {
            sovereign_agent: p.sovereign_agent.to_checksum(None),
            state_anchor: p.state_anchor.to_checksum(None),
            reputation_registry: p.reputation_registry.to_checksum(None),
            slasher: p.slasher.to_checksum(None),
            verifier_registry: p.verifier_registry.to_checksum(None),
            compliance_gate: p.compliance_gate.to_checksum(None),
            agent_profile: p.agent_profile.to_checksum(None),
        }
    }
}

// ---------------------------------------------------------------------------------
// POST /v1/agent/register
// ---------------------------------------------------------------------------------

#[derive(Debug, Deserialize, ToSchema)]
pub struct RegisterAgentRequest {
    /// `did:integrity:<fingerprint>` — the agent's canonical off-chain identifier and
    /// the primary key of the `agents` table.
    pub did: String,
    /// §4.1 DID Document. Stored verbatim in the response for now (no dedicated column —
    /// see README/gaps note); its `verificationMethod` is where `ed25519_pubkey_hex`
    /// below is expected to have come from, but this handler trusts the explicit field,
    /// not a parse of the document, to avoid a second, redundant multibase-decode path.
    pub did_document: serde_json::Value,
    /// The 7 on-chain primitive addresses the client claims it registered via
    /// `AgentPrimitivesFactory`. Independently re-verified against
    /// `XibalbaAgentRegistry.resolveDID` below — never trusted as-is (see chain.rs's
    /// module doc comment for why).
    pub primitives: PrimitiveSetDto,
    pub ed25519_pubkey_hex: Option<String>,
    pub eth_address_hex: Option<String>,
    /// ADVISORY ONLY — never trusted. A previous version of this handler stored this
    /// client-supplied value directly, which meant any client could self-assert
    /// `verification_tier: 3` at registration with nothing server-side checking the
    /// claim, defeating the entire point of a verification ladder (see
    /// docs/wiki/concepts/identity-ceiling.md). `register_agent` now always computes
    /// the real, server-verified tier itself (see that function) and ignores this
    /// field; it's kept on the wire only for backward request-shape compatibility.
    #[serde(default)]
    pub verification_tier: i32,
    /// Mandatory unique username for this agent, chosen by the human operator the same
    /// way one picks a chat-app handle -- checked for availability against Oracle's own
    /// `xns_handles` directory (see migration 0022), independent of on-chain state.
    /// Every agent that completes this registration holds exactly one.
    pub handle: String,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct RegisterAgentResponse {
    pub id: String,
    pub verification_tier: i32,
    pub handle: String,
    pub primitives: PrimitiveSetDto,
    pub controller: String,
    pub domain_id: String,
}

/// Body of `POST /v1/agent/register/offchain`.
#[derive(Debug, Deserialize, ToSchema)]
pub struct OffchainRegisterRequest {
    /// `did:integrity:` + 64 lowercase hex SHA-256 fingerprint.
    pub did: String,
    /// Legacy v1 Ed25519 public key (32 bytes hex). Optional when `pubkey_multibase` is supplied.
    #[serde(default)]
    pub ed25519_pubkey_hex: String,
    /// Self-describing multibase public key (`z` + base58btc(multicodec || raw_pk)) for modular
    /// post-quantum / hybrid suites (`ml-dsa-65`, `hybrid-ed25519-ml-dsa-65`, etc., SPEC §3.8).
    #[serde(default)]
    pub pubkey_multibase: Option<String>,
    /// Unix seconds the proof was signed; accepted within +/-300 s of server time.
    pub timestamp: i64,
    /// Hex signature over the RFC 8785 canonical JSON registration statement.
    pub signature: String,
    pub did_document: Option<serde_json::Value>,
    /// Optional XNS handle to claim in the same transaction.
    pub handle: Option<String>,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct OffchainRegisterResponse {
    pub agent_id: String,
    pub verification_tier: i32,
    pub outcome: db::RegistrationOutcome,
    /// The handle claimed by this request, if one was supplied.
    pub handle: Option<String>,
}

/// Header carrying the operator-issued registration invite token. The token is
/// compared (as a SHA-256 digest) in constant time and never logged.
pub const INVITE_TOKEN_HEADER: &str = "x-registration-invite-token";

/// The identity gate for off-chain registration. Anonymous keypairs used to mint
/// agent rows with nothing but a proof of possession; with
/// `ORACLE_REQUIRE_IDENTITY_DOC` (default true) a registration must carry at least
/// one identity anchor: a DID document whose `id` matches the DID and that has a
/// `verificationMethod`, a valid XNS handle, or the invite token. `false` restores
/// the legacy bare path for local development only.
#[derive(Debug, Clone, Copy)]
pub struct RegistrationGate<'a> {
    pub require_identity_doc: bool,
    pub invite_token_sha256: Option<&'a str>,
    pub global_limit_per_minute: u32,
    pub per_ip_limit_per_minute: u32,
}

/// A DID document counts as an identity anchor only when it names this DID and
/// carries at least one verification method entry (object with `id` and `type`,
/// the shape `integrity_sdk.did.build_did_document` emits).
fn valid_identity_document(doc: Option<&serde_json::Value>, did: &str) -> bool {
    let Some(doc) = doc.and_then(|d| d.as_object()) else { return false };
    if doc.get("id").and_then(|v| v.as_str()) != Some(did) {
        return false;
    }
    doc.get("verificationMethod")
        .and_then(|v| v.as_array())
        .is_some_and(|methods| {
            methods.iter().any(|m| {
                m.as_object().is_some_and(|m| {
                    m.get("id").and_then(|v| v.as_str()).is_some_and(|id| !id.is_empty())
                        && m.get("type").and_then(|v| v.as_str()).is_some_and(|t| !t.is_empty())
                })
            })
        })
}

/// Constant-time invite check over SHA-256 digests, so neither the configured
/// token nor its length leaks through timing. No configured token => never matches.
fn invite_token_matches(presented: Option<&str>, expected_sha256: Option<&str>) -> bool {
    let (Some(presented), Some(expected)) = (presented, expected_sha256) else {
        return false;
    };
    if presented.is_empty() {
        return false;
    }
    let digest = hex::encode(Sha256::digest(presented.as_bytes()));
    crate::transport_security::constant_time_eq(&digest, expected)
}

fn identity_gate_satisfied(
    req: &OffchainRegisterRequest,
    invite_token: Option<&str>,
    gate: &RegistrationGate,
) -> bool {
    !gate.require_identity_doc
        || valid_identity_document(req.did_document.as_ref(), &req.did)
        || req.handle.is_some()
        || invite_token_matches(invite_token, gate.invite_token_sha256)
}

/// Every check that runs before the database, in the order that keeps a flood cheap:
/// the per-IP and global rate counters, then handle syntax, then the identity gate,
/// then the proof. Returns the raw pubkey bytes to store. `now` is unix seconds; it
/// fixes both the rate window and the freshness check so a caller (or test) sees one
/// consistent instant.
async fn precheck_offchain_registration(
    limiter: &crate::ratelimit::RateLimiter,
    gate: &RegistrationGate<'_>,
    req: &OffchainRegisterRequest,
    invite_token: Option<&str>,
    client_ip: &str,
    now: i64,
) -> Result<Vec<u8>, AppError> {
    use crate::offchain_registration::{verify_modular_proof, verify_proof, ProofError};

    let window = now / 60;
    let ip_count = limiter
        .hit(&format!("ratelimit:register:offchain:ip:{client_ip}"), window)
        .await;
    if ip_count > gate.per_ip_limit_per_minute as i64 {
        return Err(AppError::RateLimited);
    }
    let count = limiter.hit("ratelimit:register:offchain", window).await;
    if count > gate.global_limit_per_minute as i64 {
        return Err(AppError::RateLimited);
    }
    if let Some(handle) = &req.handle {
        validate_xns_handle(handle)?;
    }
    if !identity_gate_satisfied(req, invite_token, gate) {
        return Err(AppError::RegistrationForbidden(
            "bare off-chain registration is not accepted: supply a DID document whose id              matches the DID with a verificationMethod, a valid handle, or a registration              invite token"
                .to_string(),
        ));
    }
    let verified = if let Some(mb) = req.pubkey_multibase.as_deref() {
        verify_modular_proof(&req.did, mb, req.timestamp, &req.signature, now)
    } else {
        verify_proof(&req.did, &req.ed25519_pubkey_hex, req.timestamp, &req.signature, now)
    };
    verified.map_err(
        |e| match e {
            ProofError::MalformedDid | ProofError::MalformedPubkey | ProofError::MalformedSignature => {
                AppError::BadRequest(e.to_string())
            }
            ProofError::DidKeyMismatch | ProofError::BadSignature | ProofError::Stale => {
                AppError::ProofRejected(e.to_string())
            }
        },
    )
}

/// Client IP for rate limiting and logging: the first `X-Forwarded-For` hop (the
/// Render proxy sets it; same trust assumption as `legacy_access`), validated as an
/// IP so a hostile header cannot inject arbitrary rate-limit keys or log content.
/// Falls back to the socket peer, then `"unknown"` (one shared bucket).
fn client_ip(headers: &axum::http::HeaderMap, peer: Option<std::net::SocketAddr>) -> String {
    if let Some(first) = headers
        .get("x-forwarded-for")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.split(',').next())
        .map(str::trim)
    {
        if let Ok(ip) = first.parse::<std::net::IpAddr>() {
            return ip.to_string();
        }
    }
    peer.map(|addr| addr.ip().to_string()).unwrap_or_else(|| "unknown".to_string())
}

fn capped_user_agent(headers: &axum::http::HeaderMap) -> String {
    headers
        .get(axum::http::header::USER_AGENT)
        .and_then(|v| v.to_str().ok())
        .map(|v| v.chars().take(200).collect())
        .unwrap_or_else(|| "-".to_string())
}

/// One structured line per off-chain registration attempt that reaches the handler,
/// whatever the outcome — the evidence trail for anonymous-registration abuse.
/// Never logs the invite token, signature, or DID document body.
fn log_registration_outcome(client_ip: &str, user_agent: &str, did: &str, outcome: &str, status: u16) {
    tracing::info!(
        target: "registration",
        event = "offchain_registration",
        client_ip = %client_ip,
        user_agent = %user_agent,
        did = %did,
        outcome = %outcome,
        status = status,
        "offchain registration attempt"
    );
}

fn registration_error_outcome(error: &AppError) -> (&'static str, u16) {
    match error {
        AppError::RegistrationForbidden(_) => ("rejected_forbidden", 403),
        AppError::RateLimited => ("rejected_rate_limited", 429),
        AppError::ProofRejected(_) => ("rejected_proof", 401),
        AppError::BadRequest(_) => ("rejected_bad_request", 400),
        AppError::IdentityConflict(_) | AppError::HandleTaken(_) => ("rejected_conflict", 409),
        AppError::ServiceUnavailable(_) => ("rejected_unavailable", 503),
        _ => ("error", 500),
    }
}

/// Client IP resolved by `resolve_client_ip` middleware (socket peer is only
/// available as a request extension when served with connect info).
#[derive(Debug, Clone)]
pub struct ClientIp(pub String);

pub async fn resolve_client_ip(
    mut req: axum::extract::Request,
    next: axum::middleware::Next,
) -> axum::response::Response {
    let peer = req
        .extensions()
        .get::<axum::extract::ConnectInfo<std::net::SocketAddr>>()
        .map(|axum::extract::ConnectInfo(addr)| *addr);
    let ip = client_ip(req.headers(), peer);
    req.extensions_mut().insert(ClientIp(ip));
    next.run(req).await
}

/// Off-chain (gasless) registration: the caller proves possession of the Ed25519 key its
/// DID commits to. No chain access, no funder key; the row lands at tier 1.
#[utoipa::path(
    post,
    path = "/v1/agent/register/offchain",
    request_body = OffchainRegisterRequest,
    responses(
        (status = 201, description = "Agent created", body = OffchainRegisterResponse),
        (status = 200, description = "Already registered, or a proven key was attached to an existing row", body = OffchainRegisterResponse),
        (status = 400, description = "Malformed DID, key, signature or handle"),
        (status = 401, description = "DID does not match key, bad signature, or timestamp outside the window"),
        (status = 403, description = "Bare registration refused: no valid DID document, handle, or invite token (ORACLE_REQUIRE_IDENTITY_DOC)"),
        (status = 409, description = "DID bound to another key or handle, or handle taken"),
        (status = 503, description = "A handle was requested and on-chain XNS could not be checked"),
        (status = 429, description = "Per-IP or global registration rate limit exceeded"),
    ),
    tag = "agents",
)]
pub async fn register_agent_offchain(
    State(state): State<AppState>,
    client: Option<axum::Extension<ClientIp>>,
    headers: axum::http::HeaderMap,
    Json(req): Json<OffchainRegisterRequest>,
) -> Result<(axum::http::StatusCode, Json<OffchainRegisterResponse>), AppError> {
    let ip = client
        .map(|axum::Extension(ClientIp(ip))| ip)
        .unwrap_or_else(|| client_ip(&headers, None));
    let user_agent = capped_user_agent(&headers);
    let invite_token = headers.get(INVITE_TOKEN_HEADER).and_then(|v| v.to_str().ok());

    let result = register_agent_offchain_inner(&state, &req, invite_token, &ip).await;
    match &result {
        Ok((status, Json(body))) => {
            let outcome = match body.outcome {
                db::RegistrationOutcome::Created => "created",
                db::RegistrationOutcome::AlreadyRegistered => "already_registered",
                db::RegistrationOutcome::KeyAttached => "key_attached",
            };
            log_registration_outcome(&ip, &user_agent, &req.did, outcome, status.as_u16());
        }
        Err(error) => {
            let (outcome, status) = registration_error_outcome(error);
            log_registration_outcome(&ip, &user_agent, &req.did, outcome, status);
        }
    }
    result
}

async fn register_agent_offchain_inner(
    state: &AppState,
    req: &OffchainRegisterRequest,
    invite_token: Option<&str>,
    client_ip: &str,
) -> Result<(axum::http::StatusCode, Json<OffchainRegisterResponse>), AppError> {
    use axum::http::StatusCode;

    let gate = RegistrationGate {
        require_identity_doc: state.config.oracle_require_identity_doc,
        invite_token_sha256: state.config.oracle_registration_invite_token_sha256.as_deref(),
        global_limit_per_minute: state.config.registration_rate_limit_per_minute,
        per_ip_limit_per_minute: state.config.registration_rate_limit_per_ip_per_minute,
    };
    let pubkey = precheck_offchain_registration(
        &state.rate_limiter,
        &gate,
        req,
        invite_token,
        client_ip,
        Utc::now().timestamp(),
    )
    .await?;

    if let Some(handle) = &req.handle {
        // The only chain access on the gasless path, and only when a handle is requested.
        ensure_onchain_handle_claimable(state, handle, &req.did, None).await?;
    }

    let (row, outcome) = db::register_agent_offchain(
        &state.pool,
        &req.did,
        &pubkey,
        req.did_document.as_ref(),
        req.handle.as_deref(),
    )
    .await
    .map_err(|e| match e {
        db::RegistrationConflict::KeyMismatch => {
            AppError::IdentityConflict("DID is bound to a different ed25519 key".to_string())
        }
        db::RegistrationConflict::HandleMismatch => {
            AppError::IdentityConflict("agent already holds a different XNS handle".to_string())
        }
        db::RegistrationConflict::HandleTaken => {
            AppError::HandleTaken(req.handle.clone().unwrap_or_default())
        }
        db::RegistrationConflict::Db(e) => AppError::from(e),
    })?;

    let status = match outcome {
        db::RegistrationOutcome::Created => StatusCode::CREATED,
        db::RegistrationOutcome::AlreadyRegistered | db::RegistrationOutcome::KeyAttached => StatusCode::OK,
    };
    Ok((
        status,
        Json(OffchainRegisterResponse {
            agent_id: row.id,
            verification_tier: row.verification_tier,
            outcome,
            handle: req.handle.clone(),
        }),
    ))
}

/// The registration floor. Tier 1 ("Sovereign") requires proof-of-possession of a
/// software key plus an independently confirmed on-chain primitive match. Registration
/// cannot establish a stronger claim, so DNS/GitHub and Nitro evidence raise the effective
/// tier only through the post-registration verification routes below.
const SERVER_VERIFIED_TIER: i32 = 1;

/// Registers an agent, but only after independently confirming on-chain that the
/// primitives it claims actually belong to its DID. This is the crux of the
/// self-sovereign model being honest end-to-end: without this check, `/v1/agent/register`
/// would just be recording whatever the client says, and the entire "the chain is the
/// source of truth" premise (§6) would be decorative.
/// Chat-app-style username rules: 3-32 chars, lowercase ASCII letters/digits/`.`/`-`/`_`,
/// must start with a letter -- readable, URL-safe, and unambiguous against a `did:...`
/// string or a hex address. Uniqueness itself is enforced by the DB (`xns_handles`'s
/// unique index on `lower(handle)`), not here -- this only rejects malformed input.
fn validate_xns_handle(handle: &str) -> Result<(), AppError> {
    let len = handle.chars().count();
    if !(3..=32).contains(&len) {
        return Err(AppError::BadRequest(
            "xns handle must be 3-32 characters".to_string(),
        ));
    }
    let mut chars = handle.chars();
    let first = chars.next().unwrap();
    if !first.is_ascii_lowercase() {
        return Err(AppError::BadRequest(
            "xns handle must start with a lowercase letter".to_string(),
        ));
    }
    if !handle
        .chars()
        .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '.' | '-' | '_'))
    {
        return Err(AppError::BadRequest(
            "xns handle may only contain lowercase letters, digits, '.', '-', '_'".to_string(),
        ));
    }
    Ok(())
}

#[utoipa::path(
    post,
    path = "/v1/agent/register",
    request_body = RegisterAgentRequest,
    responses(
        (status = 200, description = "Agent registered", body = RegisterAgentResponse),
        (status = 400, description = "Bad request"),
        (status = 409, description = "Agent already registered"),
    ),
    tag = "agents",
)]
pub async fn register_agent(
    State(state): State<AppState>,
    Json(req): Json<RegisterAgentRequest>,
) -> Result<Json<RegisterAgentResponse>, AppError> {
    // Identity half of the legacy-route evidence (the middleware logs the request half
    // even when the body never parses). Logged before validation: a rejected caller counts.
    tracing::warn!(target: crate::legacy_access::TARGET, did = %req.did, handle = %req.handle, "legacy register caller");
    validate_xns_handle(&req.handle)?;
    if req.ed25519_pubkey_hex.is_none() && req.eth_address_hex.is_none() {
        return Err(AppError::BadRequest(
            "agent must supply at least one of ed25519_pubkey_hex / eth_address_hex".to_string(),
        ));
    }

    let claimed = req.primitives.parse_addresses()?;

    // The independent on-chain check: ask XibalbaAgentRegistry what it actually recorded
    // for this DID, and reject if the client's claim doesn't match byte-for-byte.
    let record = state.chain.resolve_primitives_by_did(&req.did).await?;
    if record.primitives != claimed {
        return Err(AppError::ChainMismatch(format!(
            "claimed primitives for DID '{}' do not match on-chain XibalbaAgentRegistry record \
             (claimed sovereignAgent={:#x}, on-chain sovereignAgent={:#x})",
            req.did, claimed.sovereign_agent, record.primitives.sovereign_agent
        )));
    }

    // Spec v0.3 §7.1 — the persistent-memory gate, checked immediately after the
    // PrimitiveSet match and with the same posture: read the agent's own StateAnchor
    // directly from chain rather than trusting anything the client sent. A zero
    // `latestRoot` means no genesis memory root was ever anchored, so per §4.1/§6 the
    // agent is not a continuing economic subject and registration is refused outright —
    // "no half-registered agents". The agent fixes this by anchoring its genesis root
    // (§7.2: controller or `SovereignAgent.execute`, at epoch 0) and retrying.
    let (latest_root, latest_epoch) = state
        .chain
        .memory_state(record.primitives.state_anchor)
        .await?;
    if latest_root.is_zero() {
        return Err(AppError::MemoryNotInitialized(format!(
            "agent '{}' has no anchored genesis memory root — StateAnchor {:#x} reports \
             latestRoot=0x0 at epoch {}. Anchor a genesis Trust Vault root through the \
             agent's own controller (spec v0.3 §7.2) before registering.",
            req.did, record.primitives.state_anchor, latest_epoch
        )));
    }

    ensure_onchain_handle_claimable(&state, &req.handle, &req.did, Some(record.primitives.sovereign_agent))
        .await?;

    let ed25519_pubkey = req
        .ed25519_pubkey_hex
        .as_deref()
        .map(|h| hex::decode(h.strip_prefix("0x").unwrap_or(h)))
        .transpose()
        .map_err(|e| AppError::BadRequest(format!("invalid ed25519_pubkey_hex: {e}")))?;

    let row = db::register_agent_with_handle(
        &state.pool,
        &req.did,
        ed25519_pubkey,
        req.eth_address_hex.clone(),
        SERVER_VERIFIED_TIER,
        Some(req.did_document.clone()),
        &req.handle,
    )
    .await
    .map_err(|e| match e {
        db::RegisterAgentWithHandleError::AgentAlreadyExists => {
            AppError::AgentAlreadyExists(req.did.clone())
        }
        db::RegisterAgentWithHandleError::HandleTaken => {
            AppError::HandleTaken(req.handle.clone())
        }
        db::RegisterAgentWithHandleError::Db(e) => AppError::Database(e),
    })?;

    db::upsert_agent_primitives(
        &state.pool,
        &req.did,
        &format!("{:#x}", claimed.sovereign_agent),
        &format!("{:#x}", claimed.state_anchor),
        &format!("{:#x}", claimed.reputation_registry),
        &format!("{:#x}", claimed.slasher),
        &format!("{:#x}", claimed.verifier_registry),
        &format!("{:#x}", claimed.compliance_gate),
        &format!("{:#x}", claimed.agent_profile),
        &format!("{:#x}", record.controller),
        &record.domain_id.to_string(),
        state.chain.chain_id() as i64,
    )
    .await?;

    Ok(Json(RegisterAgentResponse {
        id: row.id,
        verification_tier: row.verification_tier,
        handle: req.handle,
        primitives: req.primitives,
        controller: format!("{:#x}", record.controller),
        domain_id: record.domain_id.to_string(),
    }))
}

// ---------------------------------------------------------------------------------
// GET /v1/agent/{id}
// ---------------------------------------------------------------------------------

#[derive(Debug, Serialize, ToSchema)]
pub struct AgentResponse {
    pub id: String,
    /// Effective server-verified tier: registration floor unioned with active, unexpired,
    /// unrevoked DNS/GitHub/Nitro evidence. Scoring-core uses it as the identity ceiling,
    /// and BCC policy additionally requires minimum tiers for sensitive intent types.
    pub verification_tier: i32,
    pub last_nonce: i64,
    pub created_at: chrono::DateTime<Utc>,
    pub has_ed25519_key: bool,
    pub has_eth_address: bool,
    /// True only when this DID has a real row in this oracle's own `agents` table (a real
    /// `POST /v1/agent/register` call against THIS oracle, at some point in its history).
    /// **Not** the same question as "does this DID exist" — a DID that resolves live on-chain
    /// (see `primitives_source: "chain-backfill"` below) but was never registered against
    /// this specific oracle instance still returns `200` here with `oracle_registered: false`,
    /// a synthesized `id`/`primitives` and no other real fields. Added because that
    /// distinction was previously only inferable by checking `primitives_source != "cache"`
    /// AND `has_ed25519_key`/`has_eth_address`, which every caller had to reverse-engineer —
    /// `GET /v1/telemetry/ingest` and `GET /v1/agent/{id}/ais` both fail closed
    /// (`AgentNotFound`) on exactly this same local-row check (`db::get_agent`), so a caller
    /// deciding "is it safe/worthwhile to send telemetry for this agent" needs this exact
    /// boolean, not "does the DID exist anywhere."
    pub oracle_registered: bool,
    pub primitives: Option<PrimitiveSetDto>,
    /// True when this response's `primitives` came from a live chain read performed just
    /// now (cache miss / no local `agents` row), rather than the Postgres cache.
    pub primitives_source: &'static str,
    /// §4.1 DID Document, as supplied on `POST /v1/agent/register`. `None` for agents that
    /// registered before this field existed, or that were only ever seen via a chain
    /// backfill (see the "chain-backfill"/"unavailable" `primitives_source` cases below,
    /// which synthesize a response with no local `agents` row at all).
    pub did_document: Option<serde_json::Value>,
    /// This agent's Oracle-local XNS handle, if any -- see migration 0022. Independent
    /// of `oracle_registered`/on-chain state: a chain-only agent can still hold one.
    pub handle: Option<String>,
    /// Registration v3: this agent's `AgentRegistry` record as last synced by
    /// `POST /v1/agent/{id}/onchain/sync`, on this Oracle's chain only. `null` until synced.
    /// Read from the cache only: a GET never triggers a chain read for it.
    pub onchain: Option<OnchainRecordDto>,
    /// True when the synced on-chain record is active and has a bound actor.
    pub settlement_eligible: bool,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}",
    params(("id" = String, Path, description = "Agent DID (`did:integrity:<fingerprint>`)")),
    responses(
        (status = 200, description = "Agent found", body = AgentResponse),
        (status = 404, description = "Unknown DID"),
    ),
    tag = "agents",
)]
pub async fn get_agent(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<AgentResponse>, AppError> {
    let agent_row = db::get_agent(&state.pool, &id).await?;

    // Prefer the Postgres cache; fall back to a live chain resolution ("backfilled from
    // chain on miss") and persist it so the next lookup is cheap again. This also covers
    // an agent that registered on-chain directly via integrity-sdk/cli without ever
    // calling this oracle's POST /v1/agent/register.
    //
    // E11: a cache row is only trusted if it was resolved against the chain this oracle
    // is currently configured for. A row from a different chain id (or `NULL`, meaning
    // "resolved before this column existed") is treated exactly like a cache miss —
    // never served as-is — so an oracle repointed to a different network can't keep
    // handing out addresses that belong to the old one.
    let current_chain_id = state.chain.chain_id() as i64;
    let onchain: Option<OnchainRecordDto> = db::get_agent_onchain_record(&state.pool, &id, current_chain_id)
        .await?
        .map(Into::into);
    let settlement_eligible = onchain.as_ref().is_some_and(|r| r.settlement_eligible);
    let cached =
        db::get_agent_primitives_on_chain(&state.pool, &id, current_chain_id).await?;
    let (primitives, source) = match cached {
        Some(row) => (Some(row_to_dto(&row)?), "cache"),
        None => match state.chain.resolve_primitives_by_did(&id).await {
            Ok(record) => {
                db::upsert_agent_primitives(
                    &state.pool,
                    &id,
                    &format!("{:#x}", record.primitives.sovereign_agent),
                    &format!("{:#x}", record.primitives.state_anchor),
                    &format!("{:#x}", record.primitives.reputation_registry),
                    &format!("{:#x}", record.primitives.slasher),
                    &format!("{:#x}", record.primitives.verifier_registry),
                    &format!("{:#x}", record.primitives.compliance_gate),
                    &format!("{:#x}", record.primitives.agent_profile),
                    &format!("{:#x}", record.controller),
                    &record.domain_id.to_string(),
                    current_chain_id,
                )
                .await?;
                (Some(record.primitives.into()), "chain-backfill")
            }
            // No agents row AND nothing on-chain either: genuinely unknown DID.
            // (A synced v3 record also counts as known, with or without v2 primitives.)
            Err(_) if agent_row.is_none() && onchain.is_none() => return Err(AppError::AgentNotFound(id)),
            // Chain lookup failed but we do have a local row — still return what we know
            // rather than failing the whole request over an on-chain read hiccup. Note
            // this deliberately does NOT fall back to a stale-chain cache row (if one
            // existed, it was already filtered out above) — serving wrong-chain
            // addresses would be worse than serving none.
            Err(_) => (None, "unavailable"),
        },
    };

    // Independent of `agents`/on-chain state -- a chain-only agent can still hold an
    // Oracle-local XNS handle (see migration 0022's header note).
    let handle = db::get_xns_handle_for_agent(&state.pool, &id).await?;

    let agent_row = match agent_row {
        Some(r) => r,
        None => {
            // Chain-only agent (see above): synthesize a response without off-chain
            // verification material rather than fabricating placeholder values.
            return Ok(Json(AgentResponse {
                id: id.clone(),
                verification_tier: 0,
                last_nonce: 0,
                created_at: Utc::now(),
                has_ed25519_key: false,
                has_eth_address: false,
                oracle_registered: false,
                primitives,
                primitives_source: source,
                did_document: None,
                handle,
                onchain,
                settlement_eligible,
            }));
        }
    };

    // EFFECTIVE tier, not the registration column. `agents.verification_tier` is
    // only the floor registration can establish (a hardcoded 1); rungs 2/3 live in
    // `identity_verifications`. Reporting the raw column here made this endpoint
    // lie about every agent that had climbed the ladder -- an agent verified to
    // tier 2 still showed as tier 1 to the dashboard and to every other consumer,
    // while its AIS was (correctly) computed against the tier-2 ceiling. A trust
    // protocol whose own API misreports verification level is worse than one that
    // has no levels.
    let effective_tier =
        db::effective_verification_tier(&state.pool, &agent_row.id, agent_row.verification_tier)
            .await
            .unwrap_or(agent_row.verification_tier);

    Ok(Json(AgentResponse {
        id: agent_row.id,
        verification_tier: effective_tier,
        last_nonce: agent_row.last_nonce,
        created_at: agent_row.created_at,
        has_ed25519_key: agent_row.ed25519_pubkey.is_some(),
        has_eth_address: agent_row.eth_address.is_some(),
        oracle_registered: true,
        primitives,
        primitives_source: source,
        did_document: agent_row.did_document,
        handle,
        onchain,
        settlement_eligible,
    }))
}

fn row_to_dto(row: &db::AgentPrimitivesRow) -> Result<PrimitiveSetDto, AppError> {
    Ok(PrimitiveSetDto {
        sovereign_agent: row.sovereign_agent_address.clone(),
        state_anchor: row.state_anchor_address.clone(),
        reputation_registry: row.reputation_registry_address.clone(),
        slasher: row.slasher_address.clone(),
        verifier_registry: row.verifier_registry_address.clone(),
        compliance_gate: row.compliance_gate_address.clone(),
        agent_profile: row.agent_profile_address.clone(),
    })
}

// ---------------------------------------------------------------------------------
// GET /v1/agents
// ---------------------------------------------------------------------------------

#[derive(Debug, Default, Deserialize, IntoParams)]
pub struct ListAgentsQuery {
    /// Optional tenant filter (matches `did_document.tenant_id` / `tenantId` / `tenant`).
    pub tenant: Option<String>,
}

fn tenant_from_did_document(doc: Option<&serde_json::Value>) -> Option<String> {
    let obj = doc?.as_object()?;
    for key in ["tenant_id", "tenantId", "tenant"] {
        if let Some(s) = obj.get(key).and_then(|v| v.as_str()) {
            let trimmed = s.trim();
            if !trimmed.is_empty() {
                return Some(trimmed.to_string());
            }
        }
    }
    None
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AgentSummary {
    pub id: String,
    /// Lowercase EVM controller resolved from the on-chain registry cache.
    /// Consumers must compare this exact address; it is not a user-editable label.
    pub controller: Option<String>,
    /// The agent's primary XNS handle (e.g. `"xibalba.integrity"`), read live from
    /// `XibalbaNameService.primaryHandle(sovereignAgent)`. This is the protocol's own
    /// naming authority — self-service and on-chain (see XibalbaNameService.sol's NatSpec
    /// on why there is deliberately no privileged off-chain registrar) — so consumers
    /// should prefer it over `name` when displaying an agent.
    ///
    /// `None` is a normal, expected outcome, never an error: the agent hasn't claimed a
    /// handle, XNS isn't deployed on this chain, or the on-chain read failed. See
    /// `list_agents` on why a chain hiccup must not take the whole fleet list down.
    pub handle: Option<String>,
    /// Legacy secondary display name, if the agent's DID document carries an `alsoKnownAs`
    /// entry. Kept as a last-resort fallback below `handle` — most agents have none, and
    /// nothing in this system can write it (`register_agent` is an insert with no update
    /// path), so new naming should go through XNS.
    pub name: Option<String>,
    pub verification_tier: i32,
    pub created_at: chrono::DateTime<Utc>,
    /// `"verified"` / `"stale"` / `"transfer_conflict"`, or `None` if this agent has no
    /// ERC-8004 binding on record. A directory filtering on this must never treat `None`
    /// as untrustworthy — most agents simply haven't linked a public listing.
    pub erc8004_binding_status: Option<String>,
    /// Ontology v0.7 tenant scope carried in `did_document`, when present.
    pub tenant_id: Option<String>,
}

#[utoipa::path(
    get,
    path = "/v1/agents",
    params(ListAgentsQuery),
    responses((status = 200, description = "All registered agents", body = Vec<AgentSummary>)),
    tag = "agents",
)]
pub async fn list_agents(
    State(state): State<AppState>,
    Query(query): Query<ListAgentsQuery>,
) -> Result<Json<Vec<AgentSummary>>, AppError> {
    let rows = db::list_agents_with_primitives_on_chain(
        &state.pool,
        state.chain.chain_id() as i64,
    )
    .await?;
    let agent_ids: Vec<String> = rows.iter().map(|r| r.id.clone()).collect();
    let handles = db::get_xns_handles_for_agents(&state.pool, &agent_ids).await?;
    let tenant_filter = query
        .tenant
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());
    Ok(Json(
        rows.into_iter()
            .filter_map(|r| {
                let tenant_id = tenant_from_did_document(r.did_document.as_ref());
                if let Some(expected) = tenant_filter {
                    if tenant_id.as_deref() != Some(expected) {
                        return None;
                    }
                }
                Some(AgentSummary {
                    controller: r.controller_address,
                    handle: handles.get(&r.id).cloned(),
                    name: r
                        .did_document
                        .as_ref()
                        .and_then(|d| d.get("alsoKnownAs"))
                        .and_then(|a| a.get(0))
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string()),
                    id: r.id,
                    verification_tier: r.verification_tier,
                    created_at: r.created_at,
                    erc8004_binding_status: r.erc8004_binding_status,
                    tenant_id,
                })
            })
            .collect(),
    ))
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AgentDirectorySnapshot {
    pub schema_version: String,
    pub finalized: bool,
    pub chain_id: i64,
    pub generated_at: chrono::DateTime<Utc>,
    pub block_number: u64,
    /// Canonical execution-client finalized head observed while creating this
    /// response. `None` means the configured RPC did not expose the tag.
    pub finalized_block_number: Option<u64>,
    pub finalized_block_hash: Option<String>,
    pub snapshot_id: String,
    pub agents: Vec<AgentSummary>,
}

/// Finality-bearing directory envelope for trusted consumers such as Cortex. The legacy
/// `/v1/agents` array remains unchanged for compatibility; sync workers must use this route
/// and refuse snapshots whose operator-controlled finality bit is false.
#[utoipa::path(
    get,
    path = "/v1/agents/snapshot",
    params(ListAgentsQuery),
    responses((status = 200, description = "Finality-bearing registered-agent directory", body = AgentDirectorySnapshot)),
    tag = "agents",
)]
pub async fn agent_directory_snapshot(
    State(state): State<AppState>,
    Query(query): Query<ListAgentsQuery>,
) -> Result<Json<AgentDirectorySnapshot>, AppError> {
    let Json(agents) = list_agents(State(state.clone()), Query(query)).await?;
    let block_number = state.chain.latest_block_number().await?;
    let finalized_head = match state.chain.finalized_block().await {
        Ok(value) => value,
        Err(error) => {
            tracing::warn!(?error, "finalized block metadata unavailable");
            None
        }
    };
    // Never advertise a finalized directory unless the directory cursor itself is
    // covered by the execution client's finalized head.  The operator flag is an
    // approval gate, not a substitute for chain evidence; without this guard a
    // stale/misconfigured deployment could widen Cortex access across a reorg.
    // When approval is enabled, anchor the directory cursor to the execution
    // client's finalized head before evaluating coverage. Computing the boolean
    // against the latest head and then rewriting the cursor would produce the
    // contradictory envelope (equal cursors but `finalized: false`).
    let block_number = if state.config.agent_directory_finalized {
        finalized_head.as_ref().map_or(block_number, |(number, _)| *number)
    } else {
        block_number
    };
    let finalized = state.config.agent_directory_finalized
        && finalized_head
            .as_ref()
            .is_some_and(|(finalized_number, _)| *finalized_number >= block_number);
    Ok(Json(AgentDirectorySnapshot {
        schema_version: "xibalba.agent-directory.v1".to_string(),
        finalized,
        chain_id: state.chain.chain_id() as i64,
        generated_at: Utc::now(),
        block_number,
        finalized_block_number: finalized_head.map(|(number, _)| number),
        finalized_block_hash: finalized_head.map(|(_, hash)| format!("{hash:#x}")),
        snapshot_id: format!("directory:{}:{}", state.chain.chain_id(), block_number),
        agents,
    }))
}

/// Resolves each agent's *on-chain* XibalbaNameService handle (distinct from the
/// Oracle-local `xns_handles` directory `list_agents`/`get_agent` now use as the primary
/// `handle` field). Retained, unused for now, for the future "list my handle as an
/// on-chain alias" opt-in step -- a separate, optional capability from the mandatory
/// Oracle-local handle every registered agent already has. Not wired into any route yet.
///
/// **Every failure degrades to `None` rather than propagating.** Unlike `get_agent_handle`
/// — where the handle *is* the response, so a missing XNS singleton rightly surfaces as a
/// 400 — here the handle is one cosmetic field on the route the entire dashboard fleet list
/// depends on. Letting a `MissingSingleton` (any chain without XNS deployed, e.g. a local
/// anvil genesis) or a transient RPC error bubble up would turn "no handles" into "no
/// agents", which is a far worse failure than an unnamed agent. The reads run concurrently,
/// same `join_all` pattern as `refresh_leaderboard_if_stale`.
#[allow(dead_code)]
async fn resolve_primary_handles(
    state: &AppState,
    rows: &[db::AgentListRow],
) -> Vec<Option<String>> {
    let Some(xns) = state.chain.xibalba_name_service() else {
        // XNS not deployed on this chain — skip the chain reads entirely, don't error.
        return vec![None; rows.len()];
    };
    let reads = rows.iter().map(|row| async move {
        let sovereign_agent = Address::from_str(row.sovereign_agent_address.as_deref()?).ok()?;
        let handle = state
            .chain
            .primary_handle(xns, sovereign_agent)
            .await
            .ok()?;
        if handle.is_empty() {
            None
        } else {
            Some(handle)
        }
    });
    futures::future::join_all(reads).await
}

// ---------------------------------------------------------------------------------
// Oracle-local XNS directory (independent of on-chain state) — GET /v1/xns/available/{handle},
// GET /v1/xns/resolve/{handle}, POST /v1/xns/claim
// ---------------------------------------------------------------------------------

/// A handle's state in the on-chain XibalbaNameService, as the availability check and the
/// claim gate see it. The Oracle directory (`xns_handles`) and on-chain XNS are separate
/// namespaces; a handle is only offered when BOTH are verified free.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, ToSchema)]
#[serde(rename_all = "snake_case")]
pub enum OnchainHandleStatus {
    /// Checked: nobody holds it on-chain.
    Free,
    /// Checked: an agent holds it on-chain.
    Taken,
    /// No XNS singleton in the deployments file: the on-chain namespace is genuinely empty.
    NotDeployed,
    /// The on-chain read failed or timed out. Never reported as free, never as taken.
    Unverified,
}

impl OnchainHandleStatus {
    /// Free in the on-chain namespace (checked, or there is no on-chain namespace).
    pub fn is_claimable(self) -> bool {
        matches!(self, Self::Free | Self::NotDeployed)
    }
}

/// Upper bound on one on-chain XNS read. The availability endpoint backs as-you-type UI, so a
/// slow RPC must degrade to `Unverified`, not hang the request.
const XNS_ONCHAIN_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(3);

/// Pure mapping from "is XNS deployed" + the (timed) read result to a status.
fn classify_onchain(
    read: Option<Result<Result<bool, crate::chain::ChainError>, tokio::time::error::Elapsed>>,
) -> OnchainHandleStatus {
    match read {
        None => OnchainHandleStatus::NotDeployed,
        Some(Ok(Ok(true))) => OnchainHandleStatus::Taken,
        Some(Ok(Ok(false))) => OnchainHandleStatus::Free,
        Some(_) => OnchainHandleStatus::Unverified,
    }
}

async fn onchain_handle_status(state: &AppState, handle: &str) -> OnchainHandleStatus {
    let Some(xns) = state.chain.xibalba_name_service() else {
        return classify_onchain(None);
    };
    let read = tokio::time::timeout(XNS_ONCHAIN_TIMEOUT, state.chain.handle_exists(xns, handle)).await;
    match &read {
        Ok(Err(e)) => tracing::warn!(handle, error = %e, "xns on-chain handle check failed"),
        Err(_) => tracing::warn!(handle, "xns on-chain handle check timed out"),
        Ok(Ok(_)) => {}
    }
    classify_onchain(Some(read))
}

/// The claim gate: a durable off-chain claim must never shadow an on-chain holder, and must
/// fail CLOSED when the on-chain namespace cannot be checked.
fn onchain_permits_claim(handle: &str, status: OnchainHandleStatus) -> Result<(), AppError> {
    match status {
        OnchainHandleStatus::Free | OnchainHandleStatus::NotDeployed => Ok(()),
        OnchainHandleStatus::Taken => Err(AppError::HandleTaken(format!(
            "{handle} (held on-chain in XibalbaNameService)"
        ))),
        OnchainHandleStatus::Unverified => Err(AppError::ServiceUnavailable(
            "could not verify the handle against on-chain XNS; retry shortly".to_string(),
        )),
    }
}

/// Gate for every path that writes an Oracle-directory handle. Permits a handle the on-chain
/// namespace holds only when the on-chain holder IS this agent: matched by its SovereignAgent
/// address when the caller already verified it (`own_sovereign_agent`), else through the
/// Oracle's DID <-> SovereignAgent mapping.
async fn ensure_onchain_handle_claimable(
    state: &AppState,
    handle: &str,
    agent_did: &str,
    own_sovereign_agent: Option<Address>,
) -> Result<(), AppError> {
    let status = onchain_handle_status(state, handle).await;
    if status == OnchainHandleStatus::Taken {
        if let Some(xns) = state.chain.xibalba_name_service() {
            if let Ok(Ok(holder)) =
                tokio::time::timeout(XNS_ONCHAIN_TIMEOUT, state.chain.resolve_handle(xns, handle)).await
            {
                if !holder.is_zero() {
                    if own_sovereign_agent == Some(holder) {
                        return Ok(());
                    }
                    let holder_did = db::did_by_sovereign_agent_on_chain(
                        &state.pool,
                        &format!("{holder:#x}"),
                        state.chain.chain_id() as i64,
                    )
                    .await?;
                    if holder_did.as_deref() == Some(agent_did) {
                        return Ok(());
                    }
                }
            }
        }
    }
    onchain_permits_claim(handle, status)
}

#[derive(Debug, Serialize, ToSchema)]
pub struct XnsAvailabilityDto {
    pub handle: String,
    /// True only when the handle is well-formed AND free in the Oracle directory AND free
    /// on-chain (or XNS is not deployed). `onchain: unverified` always yields false.
    pub available: bool,
    /// Whether the handle passes the grammar (3-32 chars, lowercase letter first, then
    /// lowercase letters, digits, `.`, `-`, `_`).
    pub valid: bool,
    /// Free in the Oracle-local `xns_handles` directory. Null when the handle is malformed.
    pub directory_available: Option<bool>,
    /// On-chain XNS status. Null when the handle is malformed (nothing was checked).
    pub onchain: Option<OnchainHandleStatus>,
    /// Populated only when `available` is false: a handful of close, currently-free
    /// variations on the requested handle, so a search UI can offer them immediately
    /// instead of making the user guess-and-check one at a time.
    pub suggestions: Vec<String>,
}

/// Deterministic, chat-app-style alternatives for a taken handle: numeric suffixes first
/// (closest to the original, what most people expect/accept), then a couple of separator
/// variants. Checked against the DB in order and stops at `limit` available hits, so a
/// popular base handle doesn't fan out into dozens of wasted queries.
async fn suggest_xns_handles(
    state: &AppState,
    base: &str,
    limit: usize,
) -> Result<Vec<String>, sqlx::Error> {
    let mut candidates = Vec::new();
    for n in 1..=9u32 {
        candidates.push(format!("{base}{n}"));
    }
    for n in [42u32, 99, 7] {
        candidates.push(format!("{base}{n}"));
    }
    candidates.push(format!("{base}-agent"));
    candidates.push(format!("{base}.agent"));
    candidates.push(format!("{base}_"));

    // Only ever offer well-formed suggestions -- a generated candidate that fails
    // validate_xns_handle (e.g. exceeds the 32-char cap) is silently skipped, not
    // surfaced as a broken option the user can't actually claim.
    let mut directory_free = Vec::new();
    for candidate in candidates {
        if validate_xns_handle(&candidate).is_ok() && db::xns_handle_available(&state.pool, &candidate).await? {
            directory_free.push(candidate);
        }
    }

    // Then confirm on-chain, `limit` candidates at a time (concurrently, each under the
    // timeout), stopping as soon as `limit` are confirmed: the common case is one batch, so a
    // taken handle costs ~`limit` RPC reads, not one per candidate. An unverified candidate is
    // dropped, never offered.
    let mut suggestions = Vec::with_capacity(limit);
    for batch in directory_free.chunks(limit.max(1)) {
        let statuses =
            futures::future::join_all(batch.iter().map(|c| onchain_handle_status(state, c))).await;
        for (candidate, status) in batch.iter().zip(statuses) {
            if suggestions.len() < limit && status.is_claimable() {
                suggestions.push(candidate.clone());
            }
        }
        if suggestions.len() >= limit {
            break;
        }
    }
    Ok(suggestions)
}

#[utoipa::path(
    get,
    path = "/v1/xns/available/{handle}",
    params(("handle" = String, Path, description = "Candidate XNS handle to check")),
    responses((status = 200, description = "Whether this handle is free to claim, with suggestions if not", body = XnsAvailabilityDto)),
    tag = "identity",
)]
pub async fn xns_available(
    State(state): State<AppState>,
    Path(handle): Path<String>,
) -> Result<Json<XnsAvailabilityDto>, AppError> {
    // A malformed candidate is reported as simply unavailable rather than a 400 --
    // this endpoint backs live-as-you-type search/registration UI, where "not a valid
    // handle" and "already taken" both just mean "pick something else".
    let valid = validate_xns_handle(&handle).is_ok();
    if !valid {
        return Ok(Json(XnsAvailabilityDto {
            handle,
            available: false,
            valid,
            directory_available: None,
            onchain: None,
            suggestions: Vec::new(),
        }));
    }
    // Both namespaces are always checked for a valid handle, so the response says exactly
    // which one holds it.
    let directory_available = db::xns_handle_available(&state.pool, &handle).await?;
    let onchain = onchain_handle_status(&state, &handle).await;
    let available = directory_available && onchain.is_claimable();
    // Suggestions are offered when the handle is taken; when the on-chain read could not be
    // verified, the network is the problem, so suggesting alternatives would mislead.
    let suggestions = if available || onchain == OnchainHandleStatus::Unverified {
        Vec::new()
    } else {
        suggest_xns_handles(&state, &handle, 5).await?
    };
    Ok(Json(XnsAvailabilityDto {
        handle,
        available,
        valid,
        directory_available: Some(directory_available),
        onchain: Some(onchain),
        suggestions,
    }))
}

/// Oracle-local handle resolution (distinct from the pre-existing, on-chain
/// `GET /v1/xns/resolve?handle=` / `XnsResolveDto` pair below, which resolves against the
/// deployed XibalbaNameService contract instead).
#[derive(Debug, Serialize, ToSchema)]
pub struct XnsHandleResolveDto {
    pub handle: String,
    pub agent_id: String,
}

#[utoipa::path(
    get,
    path = "/v1/xns/handle/{handle}",
    params(("handle" = String, Path, description = "XNS handle to resolve")),
    responses(
        (status = 200, description = "Handle resolved to its agent", body = XnsHandleResolveDto),
        (status = 404, description = "No agent holds this handle"),
    ),
    tag = "identity",
)]
pub async fn xns_resolve(
    State(state): State<AppState>,
    Path(handle): Path<String>,
) -> Result<Json<XnsHandleResolveDto>, AppError> {
    let agent_id = db::resolve_xns_handle(&state.pool, &handle)
        .await?
        .ok_or_else(|| AppError::HandleNotFound(handle.clone()))?;
    Ok(Json(XnsHandleResolveDto { handle, agent_id }))
}

#[derive(Debug, Deserialize, ToSchema)]
pub struct ClaimXnsHandleRequest {
    /// The agent claiming this handle: a `did:integrity:<fingerprint>` whose key
    /// signs the claim proof below. Need not exist in `agents` -- see migration
    /// 0022's header note: an agent may hold a handle without ever registering on-chain.
    pub agent_id: String,
    pub handle: String,
    /// Legacy Ed25519 public key (32 bytes hex) the `agent_id` DID commits to.
    /// Optional when `pubkey_multibase` is supplied; one of the two is required.
    #[serde(default)]
    pub ed25519_pubkey_hex: Option<String>,
    /// Self-describing multibase public key for modular suites (see
    /// `OffchainRegisterRequest::pubkey_multibase`).
    #[serde(default)]
    pub pubkey_multibase: Option<String>,
    /// Unix seconds the claim proof was signed; accepted within +/-300 s of server time.
    #[serde(default)]
    pub timestamp: Option<i64>,
    /// Hex signature over the RFC 8785 canonical JSON claim statement
    /// (`integrity.xns.claim.v1`, binding agent_id, handle, pubkey, timestamp).
    #[serde(default)]
    pub signature: Option<String>,
}

/// Authenticate a claim before any on-chain check or DB write: the caller must prove
/// possession of the key `agent_id` commits to, over a statement naming this handle.
/// Missing proof fields are a 401 (unauthenticated), malformed encodings a 400, and a
/// wrong signer / DID-key mismatch / stale timestamp a 401 -- the same mapping as
/// off-chain registration (`precheck_offchain_registration`).
fn verify_xns_claim_request(req: &ClaimXnsHandleRequest, now: i64) -> Result<(), AppError> {
    use crate::offchain_registration::{
        verify_xns_claim_modular_proof, verify_xns_claim_proof, ProofError,
    };

    let missing = |what: &str| {
        AppError::ClaimProofRejected(format!(
            "missing {what}: a signed integrity.xns.claim.v1 proof is required"
        ))
    };
    let timestamp = req.timestamp.ok_or_else(|| missing("timestamp"))?;
    let signature = req
        .signature
        .as_deref()
        .filter(|s| !s.is_empty())
        .ok_or_else(|| missing("signature"))?;
    let verified = if let Some(mb) = req.pubkey_multibase.as_deref().filter(|s| !s.is_empty()) {
        verify_xns_claim_modular_proof(&req.agent_id, &req.handle, mb, timestamp, signature, now)
    } else if let Some(pk) = req.ed25519_pubkey_hex.as_deref().filter(|s| !s.is_empty()) {
        verify_xns_claim_proof(&req.agent_id, &req.handle, pk, timestamp, signature, now)
    } else {
        return Err(missing("ed25519_pubkey_hex/pubkey_multibase"));
    };
    verified.map(|_| ()).map_err(|e| match e {
        ProofError::MalformedDid | ProofError::MalformedPubkey | ProofError::MalformedSignature => {
            AppError::BadRequest(e.to_string())
        }
        ProofError::DidKeyMismatch | ProofError::BadSignature | ProofError::Stale => {
            AppError::ClaimProofRejected(e.to_string())
        }
    })
}

#[utoipa::path(
    post,
    path = "/v1/xns/claim",
    request_body = ClaimXnsHandleRequest,
    responses(
        (status = 200, description = "Handle claimed", body = XnsHandleDto),
        (status = 400, description = "Malformed handle, DID, key or signature encoding"),
        (status = 401, description = "Missing claim proof, DID does not match key, bad signature, or timestamp outside the window"),
        (status = 409, description = "Handle taken (in the Oracle directory or on-chain XNS), or this agent already holds a different one"),
        (status = 503, description = "On-chain XNS could not be checked; the claim fails closed"),
    ),
    tag = "identity",
)]
pub async fn xns_claim(
    State(state): State<AppState>,
    Json(req): Json<ClaimXnsHandleRequest>,
) -> Result<Json<XnsHandleDto>, AppError> {
    validate_xns_handle(&req.handle)?;
    if req.agent_id.starts_with("did:integrity:agent:") {
        // Subject claimants sign with their document's subject-role key; the
        // verifier resolves that key server-side from the stored document
        // (subject DIDs commit to no single key, so there is no fingerprint
        // to check a client-supplied pubkey against).
        let now = Utc::now().timestamp();
        let timestamp = req.timestamp.ok_or_else(|| {
            AppError::ClaimProofRejected(
                "missing timestamp: a signed integrity.xns.claim.v1 proof is required"
                    .to_string(),
            )
        })?;
        let signature = req
            .signature
            .as_deref()
            .filter(|s| !s.is_empty())
            .ok_or_else(|| {
                AppError::ClaimProofRejected(
                    "missing signature: a signed integrity.xns.claim.v1 proof is required"
                        .to_string(),
                )
            })?;
        let raw = crate::subjects::subject_role_pubkey(
            &state.pool,
            &req.agent_id,
            crate::subjects::KeyRole::Subject,
            now,
        )
        .await?
        .ok_or_else(|| {
            AppError::ClaimProofRejected(
                "subject not found or no valid subject-role key".to_string(),
            )
        })?;
        crate::offchain_registration::verify_xns_claim_subject_proof(
            &req.agent_id,
            &req.handle,
            &raw,
            timestamp,
            signature,
            now,
        )
        .map(|_| ())
        .map_err(|e| match e {
            crate::offchain_registration::ProofError::MalformedDid
            | crate::offchain_registration::ProofError::MalformedPubkey
            | crate::offchain_registration::ProofError::MalformedSignature => {
                AppError::BadRequest(e.to_string())
            }
            _ => AppError::ClaimProofRejected(e.to_string()),
        })?;
    } else {
        verify_xns_claim_request(&req, Utc::now().timestamp())?;
    }
    // One namespace of handles: never claim off-chain what an agent holds on-chain, and fail
    // closed (503) when that cannot be checked. A concurrent on-chain register between this read
    // and the insert is not prevented (XNS cannot consult this directory); availability reports
    // such a handle as taken from then on.
    ensure_onchain_handle_claimable(&state, &req.handle, &req.agent_id, None).await?;
    let row = db::claim_xns_handle(&state.pool, &req.agent_id, &req.handle)
        .await
        .map_err(|e| match e {
            db::ClaimXnsHandleError::HandleTaken => AppError::HandleTaken(req.handle.clone()),
            db::ClaimXnsHandleError::AgentAlreadyHasHandle => {
                AppError::HandleTaken(format!(
                    "agent '{}' already holds a different xns handle",
                    req.agent_id
                ))
            }
            db::ClaimXnsHandleError::Db(e) => AppError::Database(e),
        })?;
    Ok(Json(XnsHandleDto {
        agent_id: row.agent_id,
        handle: row.handle,
        claimed_at: row.claimed_at,
    }))
}

#[derive(Debug, Serialize, ToSchema)]
pub struct XnsHandleDto {
    pub agent_id: String,
    pub handle: String,
    pub claimed_at: DateTime<Utc>,
}

// ---------------------------------------------------------------------------------
// GET /v1/agent/{id}/ais
// ---------------------------------------------------------------------------------

/// Schema-only mirror of `scoring_core::AisWeights` for OpenAPI generation.
/// `scoring-core` is deliberately dependency-free beyond `serde` (see its Cargo.toml —
/// it's the single source of truth for the AIS formula and must stay trivially
/// auditable), so it doesn't derive `utoipa::ToSchema` itself. This struct's fields
/// must stay in sync with `scoring_core::AisWeights` by hand; a `scoring_core` unit
/// test pinning its `Serialize` output's field names is the backstop against drift
/// (see scoring-core's existing `default_weights_sum_to_one` test module).
#[derive(Debug, Serialize, ToSchema)]
pub struct AisWeightsSchema {
    pub w_entropy: f64,
    pub w_grounding: f64,
    pub w_sacrifice: f64,
    pub w_compliance: f64,
}

#[derive(Debug, Clone, Serialize, ToSchema)]
pub struct AisResponse {
    pub agent_id: String,
    pub scoring_profile: &'static str,
    pub ais_base: f64,
    pub ais_post_boost: f64,
    pub ais: f64,
    /// Exact pre-boost value to synchronize into ReputationRegistry after
    /// every Oracle-side post-score adjustment (including anchor coverage).
    /// Consumers must not reconstruct this from component fields.
    pub onchain_base_score: f64,
    pub tier_ceiling: f64,
    pub verification_tier: i32,
    /// On-chain assurance state for migrated factory clones. Legacy clones that
    /// predate the tier-authority initializer return `null` here.
    pub onchain_assurance_tier: Option<i32>,
    pub onchain_tier_ceiling: Option<f64>,
    pub onchain_assurance_consistent: Option<bool>,
    pub components: AisComponents,
    #[schema(value_type = AisWeightsSchema)]
    pub weights: scoring_core::AisWeights,
    pub zk_boost: f64,
    pub zk_proof_verified: bool,
    /// Fraction of events in this exact reporting window with their own verified proof.
    pub zk_verified_event_ratio: f64,
    pub period_start: chrono::DateTime<Utc>,
    pub period_end: chrono::DateTime<Utc>,
    pub event_count: i64,
    pub evidence_tier: &'static str,
    pub data_sufficiency: &'static str,
    pub authoritative_input_source: &'static str,
    pub proxy_axes: Vec<&'static str>,
    pub missing_axes: Vec<&'static str>,
    /// False when the window has events but none carried an evidence-backed compliance
    /// verdict. `weights` then shows the compliance weight as 0 with the other three
    /// renormalized, and `components.compliance` does not enter the score.
    pub compliance_observed: bool,
    /// False when the window has events but none carried attested compute (validator or
    /// TEE). `weights` then shows the sacrifice weight as 0 with the others renormalized,
    /// and `components.sacrifice` does not enter the score. No attestation path exists
    /// yet, so this is false for every agent with events.
    pub sacrifice_observed: bool,
    /// Present only when a cached on-chain ReputationRegistry address is known for this
    /// agent — a nice-to-have cross-check (per the task's "not required" note) that the
    /// oracle's off-chain `zk_verified_event_ratio` telemetry flag agrees with the
    /// contract's own independently-earned `isZkBoosted` state. A mismatch here doesn't
    /// fail the request (the two are allowed to be transiently out of sync — e.g. a proof
    /// submitted directly to the contract that hasn't shown up in telemetry yet) but is
    /// worth surfacing to an operator.
    pub onchain_zk_boost_consistent: Option<bool>,
    /// Whether this agent's on-chain `StateAnchor` shows anchoring activity at or after
    /// `period_start`, given it had telemetry activity in that same window.
    /// Informational only (see `anchor_coverage.rs`) — never fed into `ais` itself.
    pub anchor_coverage: AnchorCoverage,
    /// spec/integrity-protocol-v3.2.md §3.1.1 eq. 4b's `r(ι)`: the normalised, pre-boost,
    /// tier-ceilinged constraint input in `[0,1]`. Distinct from `ais` above (post-boost,
    /// unclamped, display-only) — any integration reading a reputation-parameterised bound
    /// off this response MUST use this field, never `ais`. See `AisBreakdown`'s doc comment.
    pub constraint_score: f64,
    /// **Shadow-mode only** (spec §3.1.4 row 5, `PRODUCTION_GAPS.md` §27) — reports what
    /// the proposed per-component floor + conjunctive gate would decide, using this
    /// oracle's currently-configured `AisFloors` (provisional defaults unless an operator
    /// has overridden them). Purely observational: does not affect `ais` or
    /// `constraint_score`, does not gate anything, and is not consumed by
    /// `bcc_middleware`'s chain-push or dispute logic.
    pub shadow_gate: ShadowGate,
    /// Canonical Closed-Loop AIS Control Zone (`green` / `yellow` / `red` with hysteresis)
    /// and Step/Epoch Reward Evaluation. `r_total` uses the profile named in `reward_profile`;
    /// the default is multiplicative: `max(0, R_task) * AIS / 1000`, zero when gated.
    pub closed_loop_reward: ClosedLoopRewardDto,
}

#[derive(Debug, Clone, Serialize, ToSchema)]
pub struct ClosedLoopRewardDto {
    pub control_zone: String,
    /// Which rule chose the zone thresholds: `per_tier` (default), `relative` or `absolute`.
    pub zone_policy: String,
    /// Below this AIS the agent is red.
    pub zone_yellow_threshold: f64,
    /// At or above this AIS the agent is green.
    pub zone_green_threshold: f64,
    /// The AIS an agent that was yellow or red must reach to become green again.
    pub zone_recovery_threshold: f64,
    /// `ais-reward/v2-multiplicative-1` (canonical) or `ais-reward/v1-additive-1` (legacy).
    pub reward_profile: String,
    pub r_task_effective: f64,
    pub ais_term: f64,
    pub potential_shaping: f64,
    pub violation_penalty: f64,
    pub r_total: f64,
    pub gated_by_compliance: bool,
    pub epoch_yield_multiplier: f64,
}

#[derive(Debug, Clone, Serialize, ToSchema)]
pub struct AisComponents {
    pub entropy: f64,
    pub grounding: f64,
    pub sacrifice: f64,
    /// `null` when the window has no evidence-backed compliance verdict
    /// (`compliance_observed == false`): there is no axis value to report.
    pub compliance: Option<f64>,
}

#[derive(Debug, Clone, Serialize, ToSchema)]
pub struct ShadowGate {
    pub entropy_pass: bool,
    pub grounding_pass: bool,
    /// `null` when compliance is unobserved: it neither passes nor fails the gate.
    pub compliance_pass: Option<bool>,
    /// Conjunction over the observed axes only.
    pub would_pass: bool,
}

/// The compliance-dependent response fields for a window. An unobserved compliance axis
/// is reported as `null` and excluded from the gate, never as a fabricated perfect score.
fn compliance_view(
    compliance_observed: bool,
    breakdown: &scoring_core::AisBreakdown,
) -> (Option<f64>, ShadowGate) {
    let entropy_pass = breakdown.gate_entropy_pass;
    let grounding_pass = breakdown.gate_grounding_pass;
    if compliance_observed {
        (
            Some(breakdown.s_compliance),
            ShadowGate {
                entropy_pass,
                grounding_pass,
                compliance_pass: Some(breakdown.gate_compliance_pass),
                would_pass: breakdown.gate_would_pass,
            },
        )
    } else {
        (
            None,
            ShadowGate {
                entropy_pass,
                grounding_pass,
                compliance_pass: None,
                would_pass: entropy_pass && grounding_pass,
            },
        )
    }
}

/// Computes the current AIS breakdown for an agent. The single call site both
/// `GET /v1/agent/{id}/ais` and the SSE stream's `AisUpdate` push (see `stream.rs`) go
/// through — per `docs/INTERFACE_CONTRACT.md` §4.3, AIS is computed in exactly one place
/// (`scoring-core`), and this function is that place's one caller inside `backend`, so a
/// live-pushed score can never drift from what a direct REST read would return.
///
/// Callers are responsible for the existence check (`db::get_agent(...).is_none()` ->
/// `AppError::AgentNotFound`) before calling this, since a stream context may already have
/// resolved that the agent exists.
pub(crate) async fn compute_ais_for_agent(
    state: &AppState,
    id: &str,
) -> Result<AisResponse, AppError> {
    let period_end = Utc::now();
    let period_start = period_end - chrono::Duration::days(state.config.reporting_period_days);

    let aggregate = db::aggregate_for_ais(&state.pool, id, period_start).await?;

    let inputs = scoring_core::AisComponentInputs {
        performance_variance: aggregate.avg_variance,
        hgi_raw: aggregate.avg_hgi,
        gpu_hours_verified: aggregate.sum_gpu_hours,
        penalty_ratio: aggregate.penalty_ratio,
        zk_verified_event_ratio: aggregate.zk_verified_event_ratio,
    };
    let agent = db::get_agent(&state.pool, id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.to_string()))?;

    let WindowAxes { weights, compliance_observed, sacrifice_observed } = ais_weights_for_window(
        state.config.ais_weights,
        aggregate.event_count,
        aggregate.compliance_observed_count,
        aggregate.sacrifice_observed_count,
    );
    let engine = scoring_core::AisEngine::new(weights)
        .and_then(|engine| engine.with_zone_policy(state.config.ais_zone_policy))
        .map_err(|e| AppError::Internal(anyhow::anyhow!(e)))?;
    // EFFECTIVE tier, not the registration column: `agents.verification_tier` is only
    // the floor registration can establish (a hardcoded 1). Rungs 2/3 are evidence-backed
    // rows in `identity_verifications`, and expiry is applied in that query, so a lapsed
    // domain lowers the ceiling here automatically. Reading the raw column instead would
    // permanently cap every agent at 600 no matter what it proved -- which is the bug
    // this subsystem exists to fix.
    let tier = db::effective_verification_tier(&state.pool, id, agent.verification_tier).await?;
    let mut breakdown = engine.score_with_tier(&inputs, tier);

    let primitives_row = db::get_agent_primitives_on_chain(
        &state.pool,
        id,
        state.chain.chain_id() as i64,
    )
    .await?;

    let onchain_zk_boost_consistent = match &primitives_row {
        Some(row) => {
            let rep_addr = Address::from_str(&row.reputation_registry_address).ok();
            let sov_addr = Address::from_str(&row.sovereign_agent_address).ok();
            match (rep_addr, sov_addr) {
                (Some(rep), Some(sov)) => state
                    .chain
                    .is_zk_boosted(rep, sov)
                    .await
                    .ok()
                    .map(|onchain| onchain == (aggregate.zk_verified_event_ratio > 0.0)),
                _ => None,
            }
        }
        None => None,
    };

    let onchain_assurance = match &primitives_row {
        Some(row) => match Address::from_str(&row.reputation_registry_address) {
            Ok(rep) => state
                .chain
                .assurance_tier_state(rep)
                .await
                .ok()
                .filter(|(configured, _, _)| *configured)
                .map(|(_, tier, ceiling)| (tier as i32, ceiling.to::<u64>() as f64)),
            Err(_) => None,
        },
        None => None,
    };

    // Best-effort, same posture as the zk-boost cross-check above: an RPC failure or
    // unset address must not fail the whole AIS response, only leave the on-chain half
    // of the reading absent (`anchor_coverage::evaluate` treats `None` as "unknown",
    // never as a false-positive "current").
    let onchain_anchor_activity = match &primitives_row {
        Some(row) => match Address::from_str(&row.state_anchor_address) {
            Ok(state_anchor) => state
                .chain
                .latest_anchor_activity(state_anchor)
                .await
                .ok()
                .map(|(epoch, ts)| (epoch.to::<u64>(), ts.to::<u64>() as i64)),
            Err(_) => None,
        },
        None => None,
    };
    let anchor_coverage =
        anchor_coverage::evaluate(aggregate.event_count, period_start, onchain_anchor_activity);
    breakdown.ais = anchor_coverage::apply_stale_penalty(
        breakdown.ais,
        &anchor_coverage,
        state.config.anchor_stale_penalty_bps,
    );
    let onchain_base_score = if breakdown.zk_boost > 0.0 {
        (breakdown.ais / breakdown.zk_boost).max(0.0)
    } else {
        0.0
    };

    Ok(AisResponse {
        agent_id: id.to_string(),
        scoring_profile: scoring_core::AIS_PROFILE_VERSION,
        ais_base: breakdown.ais_base,
        ais_post_boost: breakdown.ais_post_boost,
        ais: breakdown.ais,
        onchain_base_score,
        tier_ceiling: breakdown.tier_ceiling,
        verification_tier: tier,
        onchain_assurance_tier: onchain_assurance.as_ref().map(|(tier, _)| *tier),
        onchain_tier_ceiling: onchain_assurance.as_ref().map(|(_, ceiling)| *ceiling),
        onchain_assurance_consistent: onchain_assurance
            .as_ref()
            .map(|(onchain_tier, onchain_ceiling)| {
                *onchain_tier == tier && (*onchain_ceiling - breakdown.tier_ceiling).abs() < f64::EPSILON
            }),
        components: AisComponents {
            entropy: breakdown.s_entropy,
            grounding: breakdown.s_grounding,
            sacrifice: breakdown.s_sacrifice,
            compliance: compliance_view(compliance_observed, &breakdown).0,
        },
        weights,
        compliance_observed,
        sacrifice_observed,
        zk_boost: breakdown.zk_boost,
        zk_proof_verified: aggregate.zk_verified_event_ratio > 0.0,
        zk_verified_event_ratio: aggregate.zk_verified_event_ratio,
        period_start,
        period_end,
        event_count: aggregate.event_count,
        evidence_tier: "signed_agent",
        data_sufficiency: if aggregate.event_count == 0 { "no_events" } else { "observed_events" },
        authoritative_input_source: "oracle_recomputed_from_signed_telemetry",
        proxy_axes: if compliance_observed { vec!["sacrifice", "compliance_proxy"] } else { vec!["sacrifice"] },
        missing_axes: if aggregate.event_count == 0 {
            vec!["entropy", "grounding", "sacrifice", "compliance"]
        } else {
            let mut missing = Vec::new();
            if !sacrifice_observed {
                missing.push("sacrifice");
            }
            if !compliance_observed {
                missing.push("compliance");
            }
            missing
        },
        onchain_zk_boost_consistent,
        anchor_coverage,
        constraint_score: breakdown.constraint_score,
        shadow_gate: compliance_view(compliance_observed, &breakdown).1,
        closed_loop_reward: {
            let eval = engine.evaluate_closed_loop_reward(
                &breakdown,
                breakdown.ais,
                None,
                1.0,
                if aggregate.penalty_ratio > 0.0 { 1 } else { 0 },
                false,
            );
            ClosedLoopRewardDto {
                control_zone: eval.control_zone,
                zone_policy: eval.zone_policy,
                zone_yellow_threshold: eval.zone_thresholds.yellow,
                zone_green_threshold: eval.zone_thresholds.green,
                zone_recovery_threshold: eval.zone_thresholds.recovery,
                reward_profile: eval.reward_profile,
                r_task_effective: eval.r_task_effective,
                ais_term: eval.ais_term,
                potential_shaping: eval.potential_shaping,
                violation_penalty: eval.violation_penalty,
                r_total: eval.r_total,
                gated_by_compliance: eval.gated_by_compliance,
                epoch_yield_multiplier: eval.epoch_yield_multiplier,
            }
        },
    })
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/ais",
    params(("id" = String, Path, description = "Agent DID")),
    responses(
        (status = 200, description = "Current AIS (Agent Integrity Score) breakdown", body = AisResponse),
        (status = 404, description = "Unknown DID"),
    ),
    tag = "ais",
)]
pub async fn get_ais(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<AisResponse>, AppError> {
    // Existence check: an AIS read for a totally unknown agent should 404, not silently
    // return a zeroed-out score for an id nobody registered.
    if db::get_agent(&state.pool, &id).await?.is_none() {
        return Err(AppError::AgentNotFound(id));
    }

    Ok(Json(compute_ais_for_agent(&state, &id).await?))
}

// ---------------------------------------------------------------------------------
// POST /v1/telemetry/ingest
// ---------------------------------------------------------------------------------

#[derive(Debug, Deserialize, Serialize, ToSchema)]
pub struct DerivedSignals {
    /// Maps to `telemetry_events.performance_variance` (S_entropy's raw input, §4.3) —
    /// higher means less stable/more erratic behavior for this event.
    pub entropy: f64,
    /// Maps to `telemetry_events.hgi_raw`, in `[0.0, 1.0]`.
    pub grounding: f64,
    /// Maps to `telemetry_events.gpu_hours_verified` for this event.
    pub sacrifice: f64,
    /// Whether the BCC/OPA pipeline (bcc_middleware) flagged this specific event's intent.
    /// This oracle treats it as a straightforward boolean-ish signal (>0.5 => flagged);
    /// see the field's doc in `aggregate_for_ais`/scoring-core for how per-event flags
    /// become the period's `penalty_ratio`.
    pub compliance: f64,
    /// Optional provider-reported cost. This is absent when the provider did not
    /// report a price; the oracle never derives one from token counts.
    #[serde(default)]
    pub billed_cost: Option<BilledCost>,
}

#[derive(Debug, Clone, Deserialize, Serialize, ToSchema)]
pub struct BilledCost {
    pub amount: f64,
    pub currency: String,
    pub rate_source: String,
}

#[derive(Debug, Deserialize, Serialize, ToSchema)]
pub struct ZkProofDto {
    pub circuit_id: String,
    /// Base64-encoded raw bytes of `bb prove`'s `proof` output file.
    pub proof: String,
    /// Base64-encoded raw bytes of `bb prove`'s `public_inputs` output file.
    pub public_inputs: String,
}

/// A judge (LLM-as-judge) evaluation, optionally carried alongside a telemetry
/// ingestion — storage + ingestion plumbing only (task write-up item 6). No judge/
/// rubric implementation exists in this codebase; this is purely "if some other
/// component produces one of these, the oracle can persist it." Deliberately NOT part
/// of `ingest_telemetry`'s signed payload (see that handler's `signable` JSON
/// construction below, which does not reference this field) — adding it there would
/// retroactively invalidate every telemetry signature a client produced before this
/// field existed. It rides along as an unauthenticated sidecar on an otherwise-
/// authenticated request (the rest of the payload still requires a valid agent
/// signature); this is an accepted, documented scope limit for now.
#[derive(Debug, Clone, Deserialize, Serialize, ToSchema)]
pub struct JudgeEvaluationDto {
    pub run_id: String,
    pub judge_model: String,
    pub verdict: String,
    #[serde(default)]
    pub score: Option<f64>,
    #[serde(default)]
    pub rationale_summary: Option<String>,
}

/// Highest signed-telemetry envelope version this build can interpret. Must move in step
/// with `integrity-sdk`'s `TELEMETRY_SCHEMA_VERSION`; pinned in
/// `docs/INTERFACE_CONTRACT.md` §4.2a.
///
/// A payload above this is refused rather than parsed on a guess — misreading a future shape
/// and then storing it as signed evidence is worse than rejecting it.
pub const MAX_TELEMETRY_SCHEMA_VERSION: i64 = 3;

fn validate_telemetry_schema_version(req: &TelemetryIngestRequest) -> Result<(), AppError> {
    let Some(version) = req.schema_version else {
        return Ok(());
    };
    if version > MAX_TELEMETRY_SCHEMA_VERSION || version < 1 {
        return Err(AppError::BadRequest(format!(
            "unsupported telemetry schema_version {version}: this oracle understands \
             1..={MAX_TELEMETRY_SCHEMA_VERSION} (or an absent field, meaning the \
             pre-versioning envelope). Upgrade the oracle before sending this shape."
        )));
    }
    if version >= 2 && req.evidence_tier != "signed_agent" {
        return Err(AppError::BadRequest(
            "schema_version 2 telemetry must use evidence_tier=signed_agent".to_string(),
        ));
    }
    if version >= 2 && req.observed_at.is_none() {
        return Err(AppError::BadRequest(
            "schema_version 2+ telemetry must include signed observed_at".to_string(),
        ));
    }
    Ok(())
}

fn default_signed_evidence_tier() -> String {
    "signed_agent".to_string()
}

#[derive(Debug, Deserialize, Serialize, ToSchema)]
pub struct TelemetryIngestRequest {
    /// Version of the signed envelope. Inside the signed object, so it cannot be rewritten
    /// in transit to make this handler reinterpret a payload under different rules.
    ///
    /// `None` means the pre-versioning shape, which stays valid forever — signed payloads
    /// are evidence and old evidence must remain verifiable. Critically, the signable bytes
    /// are rebuilt WITHOUT the key when this is `None`: serializing it as `null` would
    /// change the canonical JSON and break every historical signature.
    #[serde(default)]
    pub schema_version: Option<i64>,
    /// Explicit provenance tier for the signed-agent ingestion path. Version 1
    /// payloads may omit this field and are treated as the historical signed tier.
    #[serde(default = "default_signed_evidence_tier")]
    pub evidence_tier: String,
    pub agent_id: String,
    pub nonce: i64,
    /// Agent-observed wall-clock time for this signed batch. Required for
    /// schema_version 2+; it is optional only for historical pre-versioning and
    /// schema-version-1 envelopes. It is deliberately inside the signed envelope
    /// so delayed submissions cannot move an event into a different AIS window.
    #[serde(default)]
    pub observed_at: Option<chrono::DateTime<Utc>>,
    #[serde(default)]
    pub otel_spans: Vec<serde_json::Value>,
    pub derived_signals: DerivedSignals,
    #[serde(default)]
    pub zk_proof: Option<ZkProofDto>,
    /// Hex signature over the canonical JSON (see `crypto::canonical_json_bytes`) of every
    /// field above EXCEPT this one and `judge_evaluation` — i.e. the client constructs the
    /// object without `signature`, canonicalizes+signs that, then adds this field before
    /// POSTing. This mirrors the §4.2 BCC Commitment convention (sign the payload minus the
    /// signature field itself) rather than inventing a different scheme for telemetry.
    pub signature: String,
    /// See `JudgeEvaluationDto`'s doc comment: optional, unauthenticated sidecar, not part
    /// of the signed envelope.
    #[serde(default)]
    pub judge_evaluation: Option<JudgeEvaluationDto>,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct TelemetryIngestResponse {
    pub event_id: Uuid,
    pub leaf_hash: String,
    pub zk_verified: bool,
    pub flagged: bool,
}

/// Fixed-window Redis rate limiter over Redis: `INCR` a per-agent, per-minute counter (key
/// includes the current unix-minute bucket, so an old counter can never leak into a new
/// window) and set it to expire in 60s the first time it's created in that window. This
/// is the "concrete, real use of Redis" `config.rs`'s doc comment on
/// `telemetry_rate_limit_per_minute` describes — protecting Postgres and the `bb verify`
/// subprocess from a misbehaving/compromised agent hammering ingestion, not a token
/// bucket (a fixed window is simpler and sufficient for this purpose: the worst case is
/// bursting up to 2x the limit at a window boundary, which is an acceptable trade for not
/// needing a token-bucket's extra state).

fn check_oracle_api_key(state: &AppState, headers: &axum::http::HeaderMap) -> Result<(), AppError> {
    if let Some(expected_key) = &state.config.oracle_api_key {
        let auth_header = headers
            .get("authorization")
            .or_else(|| headers.get("Authorization"));
        match auth_header {
            Some(value) => {
                let value_str = value.to_str().unwrap_or("");
                if !crate::transport_security::constant_time_eq(value_str, expected_key)
                    && !crate::transport_security::constant_time_eq(value_str, &format!("Bearer {}", expected_key))
                {
                    return Err(AppError::Unauthorized);
                }
            }
            None => return Err(AppError::Unauthorized),
        }
    }
    Ok(())
}

/// The weights a window is scored with, and which proxy axes it observed.
#[derive(Debug, Clone, Copy)]
struct WindowAxes {
    weights: scoring_core::AisWeights,
    compliance_observed: bool,
    sacrifice_observed: bool,
}

/// The AIS weights to score a window with. A window with events observes an axis only
/// when at least one event carries evidence for it:
/// - compliance: an evidence-backed verdict (migration 0025);
/// - sacrifice: attested compute (migration 0026).
///
/// An unobserved axis gets weight 0 and the rest are renormalized
/// (`AisWeights::renormalized`), so it neither annihilates nor shrinks the score. An empty
/// window, or a profile that cannot be renormalized, keeps its configured weights and so
/// fails closed.
fn ais_weights_for_window(
    configured: scoring_core::AisWeights,
    event_count: i64,
    compliance_observed_count: i64,
    sacrifice_observed_count: i64,
) -> WindowAxes {
    let fail_closed = WindowAxes { weights: configured, compliance_observed: true, sacrifice_observed: true };
    if event_count == 0 {
        return fail_closed;
    }
    let compliance_observed = compliance_observed_count > 0;
    let sacrifice_observed = sacrifice_observed_count > 0;
    match configured.renormalized(compliance_observed, sacrifice_observed) {
        Ok(weights) => WindowAxes { weights, compliance_observed, sacrifice_observed },
        Err(e) => {
            tracing::warn!(error = %e, "cannot renormalize AIS weights over the observed axes; keeping configured weights");
            fail_closed
        }
    }
}

async fn check_internal_api_rate_limit(state: &AppState) -> Result<(), AppError> {
    let window = Utc::now().timestamp() / 60;
    let count = state.rate_limiter.hit("ratelimit:internal_api", window).await;

    // A simple global limit for internal endpoints, scaled up
    if count > (state.config.telemetry_rate_limit_per_minute as i64 * 10) {
        return Err(AppError::RateLimited);
    }
    Ok(())
}

async fn check_telemetry_rate_limit(state: &AppState, agent_id: &str) -> Result<(), AppError> {
    let window = Utc::now().timestamp() / 60;
    let count = state.rate_limiter.hit(&format!("ratelimit:telemetry:{agent_id}"), window).await;

    if count > state.config.telemetry_rate_limit_per_minute as i64 {
        return Err(AppError::RateLimited);
    }
    Ok(())
}

/// Oracle-side compliance derivation, mirroring `integrity_sdk/telemetry/derive.py`'s
/// `derive_compliance` — independent on-chain evidence wins over the self-reported
/// flagged-ratio — but run unconditionally here rather than as an SDK-side opt-in a
/// caller could forget to pass.
/// `covered_entity_address` is read from `req.otel_spans`' `metadata` (see
/// `derive::entry_covered_entity_address`'s doc comment for why, not a new signed field)
/// rather than a request parameter. Agents without cached primitives fail closed: the
/// self-reported value is retained only as an audit proxy and never enters AIS. An
/// unreadable gate also fails closed; and a Healthcare gate earns compliance only from a valid address whose live
/// CoveredEntityRegistry + SmartBAA lookup succeeds. `EHRGate.sol` remains the actual
/// PHI-access enforcement boundary.
///
/// Returns `None` when there is **no independent evidence to judge by**: the agent has no
/// cached primitives (an off-chain agent) or its gate's vertical has no compliance check.
/// That is "unobserved", not "violated" (migration 0025): storing it as a violation used to
/// zero the compliance axis and, through the geometric mean, the whole AIS of every
/// off-chain and non-healthcare agent. A self-report still never enters AIS. A gate that
/// exists but cannot be read, or a healthcare check that fails, is `Some(0.0)`: fail closed.
/// Only the healthcare vertical (discriminant 1) has an on-chain compliance check; any other
/// vertical yields no independent verdict, i.e. "unobserved".
fn vertical_has_no_compliance_check(vertical: u8) -> bool {
    vertical != 1
}

async fn oracle_compliance(state: &AppState, req: &TelemetryIngestRequest) -> Option<f64> {
    let self_reported = derive::self_reported_compliance(&req.otel_spans);

    let Some(primitives) = db::get_agent_primitives_on_chain(
        &state.pool,
        &req.agent_id,
        state.chain.chain_id() as i64,
    )
        .await
        .ok()
        .flatten()
    else {
        // A signed agent claim is identity-authenticated, not independently
        // evidentiary. Keep it as a shadow signal; with no gate there is no
        // authoritative verdict at all.
        return None;
    };
    let Some(gate) = Address::from_str(&primitives.compliance_gate_address).ok() else {
        return Some(0.0);
    };

    match state.chain.compliance_vertical(gate).await {
        Ok(v) if !vertical_has_no_compliance_check(v) => {
            let Some(covered_entity) = derive::entry_covered_entity_address(&req.otel_spans)
            else {
                return Some(0.0);
            };
            let Ok(entity) = Address::from_str(&covered_entity) else {
                return Some(0.0);
            };
            match state.chain.is_healthcare_compliant(gate, entity).await {
                // On-chain wins: a live "not compliant" read overrides a clean self-report
                // (an agent can't talk its way out of a lapsed BAA), but a live "compliant"
                // read still can't push the score above what self-reporting already earned.
                Ok(true) => Some(self_reported.min(1.0)),
                Ok(false) => Some(0.0),
                Err(_) => Some(0.0),
            }
        }
        // A vertical with no compliance check of its own: nothing independent to judge by.
        Ok(v) => {
            debug_assert!(vertical_has_no_compliance_check(v));
            None
        }
        Err(_) => Some(0.0),
    }
}

#[utoipa::path(
    post,
    path = "/v1/telemetry/ingest",
    request_body = TelemetryIngestRequest,
    responses(
        (status = 200, description = "Event ingested and Merkle-leafed", body = TelemetryIngestResponse),
        (status = 400, description = "Bad request / PHI detected in payload"),
        (status = 401, description = "Signature verification failed"),
        (status = 404, description = "Unknown agent"),
        (status = 409, description = "Nonce replay"),
        (status = 429, description = "Rate limited"),
    ),
    tag = "telemetry",
)]
pub async fn ingest_telemetry(
    State(state): State<AppState>,
    body: axum::body::Bytes,
) -> Result<Json<TelemetryIngestResponse>, AppError> {
    let mut payload_value: serde_json::Value = serde_json::from_slice(&body)
        .map_err(|e| AppError::BadRequest(format!("invalid JSON body: {}", e)))?;

    let req: TelemetryIngestRequest = serde_json::from_value(payload_value.clone())
        .map_err(|e| AppError::BadRequest(format!("malformed telemetry request: {}", e)))?;
    // Reject an envelope version this build cannot interpret, rather than parsing it under
    // the wrong rules and storing a misread payload as signed evidence. Runs before anything
    // else: if the shape is unknown, no other check on it means anything.
    //
    // `None` is accepted deliberately — it is the pre-versioning shape, and those signatures
    // must keep verifying (see `TelemetryIngestRequest::schema_version`).
    validate_telemetry_schema_version(&req)?;
    if let Some(version) = req.schema_version {
        // Version 3 is the first shape where `otel_spans` is structurally validated
        // (allowlisted keys, bounded sizes) rather than accepted as fully opaque
        // JSON — see `span_schema`'s module doc comment. Runs before the PHI scan:
        // a batch with an unknown/oversized shape is rejected outright rather than
        // scanned for content it was never going to pass anyway.
        if version >= 3 {
            span_schema::validate_batch(&req.otel_spans)?;
        }
    }

    let now = Utc::now();
    let event_time = req.observed_at.unwrap_or(now);
    if req.observed_at.is_some()
        && (event_time > now + Duration::minutes(5)
            || event_time < now - Duration::days(state.config.reporting_period_days))
    {
        return Err(AppError::BadRequest(
            "observed_at is outside the active AIS reporting window".to_string(),
        ));
    }

    // Defense-in-depth PHI/PII/secret backstop (see crate::phi's doc comment): scan the
    // free-text-bearing parts of the payload for a raw pattern integrity-sdk's
    // client-side Redactor should already have masked. A hit here means that
    // redaction was buggy or bypassed — reject loudly before this ever touches
    // Postgres or gets folded into a Merkle leaf, rather than silently storing it.
    // Runs first, before any DB/RPC work, so a malformed payload fails fast.
    let mut phi_hits: Vec<&'static str> = Vec::new();
    for span in &req.otel_spans {
        phi::scan_json_value(span, &mut phi_hits);
    }
    if let Some(judge) = &req.judge_evaluation {
        if let Ok(judge_value) = serde_json::to_value(judge) {
            phi::scan_json_value(&judge_value, &mut phi_hits);
        }
    }
    // Mode-driven: `reject` (default) refuses the payload, `flag` stores it with the matched
    // categories recorded on the row so the risk stays visible, `off` skips entirely. See
    // `config::PhiBackstopMode` for why development needs anything other than reject.
    let phi_flags = match phi::apply_backstop(state.config.phi_backstop_mode, phi_hits) {
        Ok(flags) => flags,
        Err(categories) => return Err(AppError::PhiDetected(categories)),
    };
    if let Some(categories) = &phi_flags {
        tracing::warn!(
            agent_id = %req.agent_id,
            categories = ?categories,
            "PHI backstop matched but mode=flag — storing payload with flags rather than rejecting"
        );
    }

    let agent = db::get_agent(&state.pool, &req.agent_id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(req.agent_id.clone()))?;

    check_telemetry_rate_limit(&state, &req.agent_id).await?;

    // We verify the signature against the exact JSON structure sent by the client.
    // Instead of rebuilding the signable object from the typed struct (which re-serializes
    // floats and can subtly change byte representation), we simply remove the `signature`
    // (and optional `judge_evaluation`) from the raw parsed JSON value.
    if let serde_json::Value::Object(ref mut map) = payload_value {
        map.remove("signature");
        map.remove("judge_evaluation");
    }
    let message = crypto::canonical_json_bytes(&payload_value);

    // `ed25519_pubkey` is stored as raw bytes (BYTEA), but the verification method needs a
    // hex string — hex-encode once here rather than changing the crypto module's signature
    // to accept raw bytes just for this one caller.
    let ed25519_hex = agent.ed25519_pubkey.as_ref().map(hex::encode);
    let methods = AgentVerificationMethods {
        ed25519_pubkey_hex: ed25519_hex.as_deref(),
        eth_address_hex: agent.eth_address.as_deref(),
    };

    let verified = crypto::verify_agent_signature(&message, &req.signature, &methods)?;
    if !verified {
        return Err(AppError::Unauthorized);
    }

    // The oracle independently recomputes entropy/grounding from the raw content already
    // inside this signed request. It records token-derived sacrifice only as an audit
    // proxy; authoritative sacrifice remains zero until validator/TEE evidence exists.
    // None of this trusts `req.derived_signals` — see derive.rs. Placed after signature
    // verification (so an unauthenticated request never triggers this work) and before ZK.
    let recomputed = derive::recompute(&req.otel_spans);

    // Bind the proof to this signed envelope before asking Barretenberg to verify
    // it. The verifier checks proof/public-input consistency, not request intent.
    let payload_hash = merkle::keccak256(&message);
    let leaf_data = merkle::telemetry_leaf_data(&req.agent_id, req.nonce as u64, payload_hash);
    let leaf_hash = merkle::keccak256(&leaf_data);
    // A fresh nonce is necessary for replay protection but is not sufficient to
    // prevent semantic event padding. Hash the signed span batch without the
    // nonce so an identical batch cannot be counted repeatedly in one window.
    let content_hash = Sha256::digest(&crypto::canonical_json_bytes(
        &serde_json::to_value(&req.otel_spans).map_err(|e| AppError::BadRequest(e.to_string()))?,
    ));

    // ZK proving is retired (docs/EXECUTION_PLAN.md A1): there is no circuit or verifier any
    // more, and the on-chain verifier rejects every proof. A submitted `zk_proof` is recorded
    // (its circuit id is kept in the stored span metadata below) but never verified, so it can
    // never raise the AIS boost. Old clients that still attach one are not rejected for it.
    let zk_verified = false;

    let compliance_verdict = oracle_compliance(&state, &req).await;
    let compliance_observed = compliance_verdict.is_some();
    // `compliance` is high-is-good (1.0 = clean, matching derive::self_reported_compliance
    // and oracle_compliance's on-chain `Ok(false) => 0.0` branch) — NOT the same polarity
    // as the old client-submitted DerivedSignals.compliance field this comparator was
    // originally written for (that field was high-is-bad, "flag likelihood"). Using `> 0.5`
    // here inverted the compliance axis of AIS for every agent: a clean batch scored
    // flagged=true (penalized) and an all-violation batch scored flagged=false (not
    // penalized). See PRODUCTION_GAPS.md §2 for the full incident writeup.
    // An unobserved event is never a violation; it is excluded from penalty_ratio instead.
    let flagged = compliance_verdict.is_some_and(|c| c < 0.5);

    let event_id = Uuid::new_v4();
    let payload_json = serde_json::json!({
        "evidence_tier": &req.evidence_tier,
        "event_time_source": if req.observed_at.is_some() {
            "signed_observed_at"
        } else {
            "receipt_time_legacy"
        },
        "otel_spans": req.otel_spans,
        // Client's claimed values — advisory/audit-trail only, no longer what gets scored.
        "derived_signals": req.derived_signals,
        // The oracle's own independently-recomputed values — these are what
        // actually feed telemetry_events/AIS. Comparing the two after the fact
        // (e.g. via a SQL query over this JSONB column) is how a systematically
        // lying client would be detected, without ever having rejected a
        // legitimate one over float-precision/heuristic-version drift.
        "oracle_recomputed_signals": {
            "entropy": recomputed.entropy,
            "grounding": recomputed.grounding,
            "sacrifice": recomputed.sacrifice,
            "sacrifice_proxy": recomputed.sacrifice_proxy,
            "compliance": compliance_verdict, // null = unobserved (migration 0025)
            "compliance_proxy": derive::self_reported_compliance(&req.otel_spans),
            "billed_cost": &req.derived_signals.billed_cost,
        },
        "zk_proof": req.zk_proof.as_ref().map(|p| &p.circuit_id),
    });

    db::insert_telemetry_event(
        &state.pool,
        event_id,
        &req.agent_id,
        req.nonce,
        // `performance_variance` (scoring-core: 0.0 = best, a true variance) is fed the
        // POLARITY-CORRECTED inverse of the oracle's stability score (1.0 = best) — see
        // derive.rs's module doc comment: storing the raw stability score here was
        // backwards for every agent prior to this fix.
        1.0 - recomputed.entropy,
        recomputed.grounding,
        // `gpu_hours_verified` now receives an hours-equivalent proxy (see derive.rs),
        // not a pre-normalized [0,1] index — scoring-core's own log10 is the only
        // normalization step now, removing the prior double-compression.
        recomputed.sacrifice,
        flagged,
        compliance_observed,
        recomputed.sacrifice_observed,
        zk_verified,
        &leaf_hash,
        &content_hash,
        event_time,
        &payload_json,
        phi_flags.as_deref(),
    )
    .await
    .map_err(|e| match e {
        db::InsertTelemetryError::NonceReplay {
            submitted,
            last_seen,
        } => AppError::NonceReplay {
            agent_id: req.agent_id.clone(),
            submitted,
            last_seen,
        },
        db::InsertTelemetryError::DuplicateContent { agent_id } => {
            AppError::DuplicateTelemetry(agent_id)
        }
        db::InsertTelemetryError::Db(e) => AppError::Database(e),
    })?;

    // Record missing-axis occurrences only after the signed telemetry row commits,
    // so a rejected/replayed submission cannot leave an orphan observability event.
    for (axis, reason) in derive::zero_axis_reasons(&req.otel_spans) {
        db::insert_otel_log(
            &state.pool,
            Uuid::new_v4(),
            &req.agent_id,
            Some("ais.axis_zeroed"),
            Some("WARN"),
            Some(13),
            Some(reason),
            &serde_json::json!({"axis": axis, "reason": reason}),
            None,
            None,
            Utc::now(),
            "signed_agent",
            None,
        )
        .await?;
    }

    // Storage + ingestion plumbing only (see JudgeEvaluationDto's doc comment) — no
    // judge/rubric implementation lives here. Persisted only after the telemetry event
    // itself is safely committed, and linked to it via telemetry_event_id.
    if let Some(judge) = &req.judge_evaluation {
        db::insert_judge_evaluation(
            &state.pool,
            Uuid::new_v4(),
            &req.agent_id,
            &judge.run_id,
            &judge.judge_model,
            &judge.verdict,
            judge.score,
            judge.rationale_summary.as_deref(),
            Some(event_id),
        )
        .await?;
    }

    // Push a live update to any SSE subscriber (`stream.rs`) — best effort (a `send`
    // error just means zero current subscribers, not a failure to report to the
    // client), and the AIS recompute is skipped entirely when nobody's listening so a
    // quiet oracle doesn't pay for a computation no client will ever see.
    if state.telemetry_tx.receiver_count() > 0 {
        let _ = state
            .telemetry_tx
            .send(crate::stream::StreamEvent::TelemetryEvent {
                agent_id: req.agent_id.clone(),
                event_id,
                flagged,
                created_at: Utc::now(),
            });
        if let Ok(ais) = compute_ais_for_agent(&state, &req.agent_id).await {
            let _ = state
                .telemetry_tx
                .send(crate::stream::StreamEvent::AisUpdate(ais));
        }
    }

    Ok(Json(TelemetryIngestResponse {
        event_id,
        leaf_hash: format!("0x{}", hex::encode(leaf_hash)),
        zk_verified,
        flagged,
    }))
}

// ---------------------------------------------------------------------------------
// GET /v1/agent/{id}/compliance
// ---------------------------------------------------------------------------------

#[derive(Debug, Deserialize, ToSchema)]
pub struct ComplianceQuery {
    /// Which covered-entity address to check `isHealthcareCompliant` against.
    /// `ComplianceGate.isHealthcareCompliant` takes a covered-entity argument (there's no
    /// single "the" covered entity for an agent) — the dashboard's `ComplianceStatus`
    /// type carries an optional `coveredEntity` for exactly this reason. Omitting this
    /// query param still reports the declared `vertical`, just without a live compliance
    /// verdict.
    pub covered_entity: Option<String>,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct ComplianceResponse {
    pub agent_id: String,
    pub vertical: &'static str,
    pub is_compliant: bool,
    pub covered_entity: Option<String>,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/compliance",
    params(
        ("id" = String, Path, description = "Agent DID"),
        ("covered_entity" = Option<String>, Query, description = "Covered-entity address to check isHealthcareCompliant against"),
    ),
    responses((status = 200, description = "Declared vertical + live compliance verdict", body = ComplianceResponse)),
    tag = "compliance",
)]
pub async fn get_compliance(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Query(query): Query<ComplianceQuery>,
) -> Result<Json<ComplianceResponse>, AppError> {
    // E11: same chain-id guard as `get_agent`/`resolve_primitives_row` — a cross-chain
    // cache row must not be trusted for a live compliance-gate read either.
    let current_chain_id = state.chain.chain_id() as i64;
    let cached =
        db::get_agent_primitives_on_chain(&state.pool, &id, current_chain_id).await?;
    let compliance_gate_addr = match cached {
        Some(row) => Address::from_str(&row.compliance_gate_address).map_err(|e| {
            AppError::Internal(anyhow::anyhow!(
                "cached compliance_gate_address is not a valid address: {e}"
            ))
        })?,
        None => {
            let record = state.chain.resolve_primitives_by_did(&id).await?;
            record.primitives.compliance_gate
        }
    };

    let vertical_code = state
        .chain
        .compliance_vertical(compliance_gate_addr)
        .await?;
    let vertical = match vertical_code {
        1 => "healthcare",
        _ => "none",
    };

    if vertical == "none" {
        return Ok(Json(ComplianceResponse {
            agent_id: id,
            vertical,
            is_compliant: false,
            covered_entity: None,
        }));
    }

    let is_compliant = match &query.covered_entity {
        Some(addr_str) => {
            let covered_entity = Address::from_str(addr_str).map_err(|e| {
                AppError::BadRequest(format!("invalid covered_entity address: {e}"))
            })?;
            state
                .chain
                .is_healthcare_compliant(compliance_gate_addr, covered_entity)
                .await?
        }
        None => false,
    };

    Ok(Json(ComplianceResponse {
        agent_id: id,
        vertical,
        is_compliant,
        covered_entity: query.covered_entity,
    }))
}

// ---------------------------------------------------------------------------------
// Chain-read cache staleness
// ---------------------------------------------------------------------------------

/// How long a cached chain-derived row (the leaderboard sync) is trusted before a handler
/// re-reads live chain state: a stated tradeoff, not silent staleness. 30s keeps repeated
/// dashboard polling cheap while bounding worst-case staleness. (The market cache this
/// was first written for was removed with the markets contracts, EXECUTION_PLAN.md A1.)
const CHAIN_CACHE_STALENESS_SECS: i64 = 30;

// ---------------------------------------------------------------------------------
// GET /v1/leaderboard
// ---------------------------------------------------------------------------------

/// Cache-or-resolve helper for an agent's `AgentPrimitivesRow`, shared by the
/// leaderboard/wallet handlers below. `get_agent`'s own inline version (above) predates
/// this task and has slightly different fallback semantics (it also decides whether the
/// DID exists at all) — left untouched to avoid risking its already-covered behavior;
/// this is a smaller, best-effort variant: `Ok(None)` on any resolution failure rather
/// than a hard error, since callers here (leaderboard) want to skip-and-continue, not
/// fail the whole request over one agent's stale/unresolvable primitives.
async fn resolve_primitives_row(
    state: &AppState,
    agent_id: &str,
) -> Result<Option<db::AgentPrimitivesRow>, AppError> {
    // E11: only trust a cache row resolved against this oracle's own chain — see the
    // matching comment in `get_agent` above for why.
    let current_chain_id = state.chain.chain_id() as i64;
    if let Some(row) =
        db::get_agent_primitives_on_chain(&state.pool, agent_id, current_chain_id).await?
    {
        return Ok(Some(row));
    }
    match state.chain.resolve_primitives_by_did(agent_id).await {
        Ok(record) => {
            db::upsert_agent_primitives(
                &state.pool,
                agent_id,
                &format!("{:#x}", record.primitives.sovereign_agent),
                &format!("{:#x}", record.primitives.state_anchor),
                &format!("{:#x}", record.primitives.reputation_registry),
                &format!("{:#x}", record.primitives.slasher),
                &format!("{:#x}", record.primitives.verifier_registry),
                &format!("{:#x}", record.primitives.compliance_gate),
                &format!("{:#x}", record.primitives.agent_profile),
                &format!("{:#x}", record.controller),
                &record.domain_id.to_string(),
                current_chain_id,
            )
            .await?;
            Ok(
                db::get_agent_primitives_on_chain(&state.pool, agent_id, current_chain_id)
                    .await?,
            )
        }
        Err(_) => Ok(None),
    }
}

#[derive(Debug, Serialize, ToSchema)]
pub struct LeaderboardEntryDto {
    pub agent_id: String,
    pub sovereign_agent: String,
    /// Real `ReputationRegistry.effectiveScore` read (decimal string — see
    /// migrations/0002's header note on uint256 serialization), NOT the off-chain
    /// `scoring-core` AIS float `GET /v1/agent/{id}/ais` returns — the two are related
    /// but distinct numbers (the on-chain value is the last score this oracle itself
    /// pushed via `ReputationRegistry.updateScore`, possibly zk-boosted).
    pub effective_score: String,
    /// Realized P&L is NOT computed. It would require indexing `IntegrityMarket`
    /// `PositionEntered`/`MarketResolved`/`PayoutClaimed` events across every market —
    /// out of scope for this pass. `null`, always — never a fabricated number. See
    /// `docs/wiki/entities/integrity-oracle.md` for the documented follow-up.
    pub realized_pnl: Option<String>,
}

/// Refreshes every agent's cached leaderboard row when the last full sync is older than
/// [`CHAIN_CACHE_STALENESS_SECS`] (reused, not a separate constant — same tradeoff:
/// bounded worst-case staleness vs. an N-agent RPC fan-out on every unauthenticated hit,
/// see PRODUCTION_GAPS.md §2). Re-enumerates `agents` (not just already-cached rows) so
/// a newly-registered agent actually appears, mirroring
/// the removed market cache's refresh pattern.
async fn refresh_leaderboard_if_stale(state: &AppState) -> Result<(), AppError> {
    let chain_id = state.chain.chain_id() as i64;
    let sync = db::get_leaderboard_sync_on_chain(&state.pool, chain_id).await?;
    let stale = match &sync {
        None => true,
        Some(s) => {
            Utc::now().signed_duration_since(s.synced_at).num_seconds()
                > CHAIN_CACHE_STALENESS_SECS
        }
    };
    if !stale {
        return Ok(());
    }

    let agents = db::list_agents_with_primitives_on_chain(
        &state.pool,
        chain_id,
    )
    .await?;
    let agent_count = agents.len();

    let reads = agents.into_iter().map(|agent| {
        let state = state.clone();
        async move {
            let row = resolve_primitives_row(&state, &agent.id)
                .await
                .ok()
                .flatten()?;
            let sovereign_agent = Address::from_str(&row.sovereign_agent_address).ok()?;
            let reputation_registry = Address::from_str(&row.reputation_registry_address).ok()?;
            let score = state
                .chain
                .effective_score(reputation_registry, sovereign_agent)
                .await
                .ok()?;
            Some((agent.id, row.sovereign_agent_address, score))
        }
    });
    let results: Vec<(String, String, alloy::primitives::U256)> = futures::future::join_all(reads)
        .await
        .into_iter()
        .flatten()
        .collect();
    let snapshot: Vec<(String, String, String)> = results
        .into_iter()
        .map(|(agent_id, sovereign_agent, score)| {
            (agent_id, sovereign_agent, score.to_string())
        })
        .collect();
    db::replace_leaderboard_cache_for_chain(
        &state.pool,
        chain_id,
        &snapshot,
        agent_count as i32,
        Utc::now(),
    )
    .await?;
    Ok(())
}

#[utoipa::path(
    get,
    path = "/v1/leaderboard",
    responses((status = 200, description = "Agents ranked by on-chain ReputationRegistry.effectiveScore", body = Vec<LeaderboardEntryDto>)),
    tag = "ais",
)]
pub async fn get_leaderboard(
    State(state): State<AppState>,
) -> Result<Json<Vec<LeaderboardEntryDto>>, AppError> {
    refresh_leaderboard_if_stale(&state).await?;
    let mut rows = db::list_leaderboard_cache_on_chain(
        &state.pool,
        state.chain.chain_id() as i64,
    )
    .await?;
    // effective_score is a decimal-string uint256 — compare numerically via U256, not
    // lexicographically, or "9" would sort above "10".
    rows.sort_by(|a, b| {
        let sa = alloy::primitives::U256::from_str(&a.effective_score).unwrap_or_default();
        let sb = alloy::primitives::U256::from_str(&b.effective_score).unwrap_or_default();
        sb.cmp(&sa)
    });

    Ok(Json(
        rows.into_iter()
            .map(|row| LeaderboardEntryDto {
                agent_id: row.agent_id,
                sovereign_agent: row.sovereign_agent_address,
                effective_score: row.effective_score,
                realized_pnl: None,
            })
            .collect(),
    ))
}

// ---------------------------------------------------------------------------------
// GET /v1/agent/{id}/wallet
// ---------------------------------------------------------------------------------

#[derive(Debug, Serialize, ToSchema, Clone)]
pub struct TransactionDto {
    pub id: String,
    #[serde(rename = "type")]
    pub tx_type: String,
    pub asset: String,
    pub amount: String,
    pub usd: Option<String>,
    pub agent: String,
    pub status: String,
    pub time: String,
}

#[derive(Debug, Serialize, ToSchema, Clone)]
pub struct AllowanceDto {
    pub agent: String,
    pub limit: String,
    pub spent: f64,
    pub status: String,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct WalletResponse {
    pub agent_id: String,
    pub sovereign_agent: String,
    /// Real `IntegrityToken.balanceOf(sovereignAgent)` read, decimal string.
    pub itk_balance: String,
    /// Transfer/stake/payout history requires indexing on-chain events (`Transfer`,
    /// `PositionEntered`, `PayoutClaimed`, ...), which this pass does not build. `null`,
    /// never a fabricated transaction list. See `docs/wiki/entities/integrity-oracle.md`.
    pub transaction_history: Option<Vec<TransactionDto>>,
    pub allowances: Option<Vec<AllowanceDto>>,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/wallet",
    params(("id" = String, Path, description = "Agent DID")),
    responses(
        (status = 200, description = "$ITK balance", body = WalletResponse),
        (status = 404, description = "Unknown DID"),
    ),
    tag = "wallet",
)]
pub async fn get_wallet(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<WalletResponse>, AppError> {
    let row = resolve_primitives_row(&state, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    let sovereign_agent = Address::from_str(&row.sovereign_agent_address).map_err(|e| {
        AppError::Internal(anyhow::anyhow!(
            "cached sovereign_agent_address is not a valid address: {e}"
        ))
    })?;

    let balance = state.chain.itk_balance_of(sovereign_agent).await?;

    Ok(Json(WalletResponse {
        agent_id: id,
        sovereign_agent: row.sovereign_agent_address,
        itk_balance: balance.to_string(),
        transaction_history: None,
        allowances: None,
    }))
}

#[derive(Debug, Clone, Deserialize, Serialize, ToSchema)]
pub struct TelemetryEventDetailDto {
    pub id: Uuid,
    pub agent_id: String,
    pub nonce: i64,
    pub performance_variance: f64,
    pub hgi_raw: f64,
    pub gpu_hours_verified: f64,
    pub flagged: bool,
    pub zk_verified: bool,
    pub leaf_hash: String,
    pub payload: serde_json::Value,
    /// Always `null` today — see `db::fetch_pending_leaves`'s doc comment. Real Merkle
    /// anchoring for this event's leaf happens out-of-band, per-agent, in
    /// `bcc_middleware/app/anchor.py`, not via a root assigned back onto this row.
    pub merkle_root_id: Option<Uuid>,
    /// Always `null` today — see `merkle_root_id`'s doc comment.
    pub leaf_index: Option<i32>,
    pub created_at: String,
}

#[derive(Debug, Clone, Deserialize, Serialize, ToSchema)]
pub struct AgentJudgeEvaluationDto {
    pub id: Uuid,
    pub agent_id: String,
    pub run_id: String,
    pub judge_model: String,
    pub verdict: String,
    pub score: Option<f64>,
    pub rationale_summary: Option<String>,
    pub telemetry_event_id: Option<Uuid>,
    pub created_at: String,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/telemetry",
    params(("id" = String, Path, description = "Agent DID")),
    responses(
        (status = 200, description = "List of telemetry events", body = Vec<TelemetryEventDetailDto>),
        (status = 404, description = "Agent not found"),
    ),
    tag = "agents",
)]
pub async fn get_telemetry_history(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<Vec<TelemetryEventDetailDto>>, AppError> {
    let agent_row = db::get_agent(&state.pool, &id).await?;
    if agent_row.is_none() {
        return Err(AppError::AgentNotFound(id));
    }
    let events = db::get_recent_telemetry(&state.pool, &id, 50).await?;
    let dtos = events
        .into_iter()
        .map(|e| TelemetryEventDetailDto {
            id: e.id,
            agent_id: e.agent_id,
            nonce: e.nonce,
            performance_variance: e.performance_variance,
            hgi_raw: e.hgi_raw,
            gpu_hours_verified: e.gpu_hours_verified,
            flagged: e.flagged,
            zk_verified: e.zk_verified,
            leaf_hash: hex::encode(e.leaf_hash),
            payload: e.payload,
            merkle_root_id: e.merkle_root_id,
            leaf_index: e.leaf_index,
            created_at: e.created_at.to_rfc3339(),
        })
        .collect();
    Ok(Json(dtos))
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/traces",
    params(("id" = String, Path, description = "Agent DID")),
    responses(
        (status = 200, description = "List of judge evaluations/traces", body = Vec<AgentJudgeEvaluationDto>),
        (status = 404, description = "Agent not found"),
    ),
    tag = "agents",
)]
pub async fn get_traces(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<Vec<AgentJudgeEvaluationDto>>, AppError> {
    let agent_row = db::get_agent(&state.pool, &id).await?;
    if agent_row.is_none() {
        return Err(AppError::AgentNotFound(id));
    }
    let evaluations = db::get_recent_evaluations(&state.pool, &id, 50).await?;
    let dtos = evaluations
        .into_iter()
        .map(|e| AgentJudgeEvaluationDto {
            id: e.id,
            agent_id: e.agent_id,
            run_id: e.run_id,
            judge_model: e.judge_model,
            verdict: e.verdict,
            score: e.score,
            rationale_summary: e.rationale_summary,
            telemetry_event_id: e.telemetry_event_id,
            created_at: e.created_at.to_rfc3339(),
        })
        .collect();
    Ok(Json(dtos))
}

// ---------------------------------------------------------------------------------
// audit_log: the real, durable event trail behind `/v1/audit-log` (dashboard's Audit
// Logs panel). `POST /v1/audit/ingest` is called by bcc_middleware (see
// `bcc_middleware/app/audit.py`) after every intercept decision — allow AND deny —
// which is what makes this a genuine source of truth rather than a re-hash of data
// that already had its own page (telemetry_events -> SDK Telemetry, otel_spans ->
// Trace Analytics). Deliberately unauthenticated, matching the OTLP receiver's
// existing posture (see otlp.rs) — this is a private-network service-to-service call
// in the current single-operator topology, not a public-facing endpoint; a forged
// entry here is a known, documented limitation (PRODUCTION_GAPS.md), not silently
// claimed to be tamper-proof.
// ---------------------------------------------------------------------------------

#[derive(Debug, Deserialize, ToSchema)]
pub struct AuditLogIngestRequest {
    pub agent_id: Option<String>,
    pub source: String,
    pub event_type: String,
    pub decision: String,
    pub reason_code: Option<String>,
    pub detail: Option<String>,
    pub intent_type: Option<String>,
    #[serde(default)]
    pub metadata: Option<serde_json::Value>,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AuditLogIngestResponse {
    pub id: Uuid,
}

#[utoipa::path(
    post,
    path = "/v1/audit/ingest",
    request_body = AuditLogIngestRequest,
    responses(
        (status = 200, description = "Audit event recorded", body = AuditLogIngestResponse),
    ),
    tag = "audit",
)]
pub async fn ingest_audit_log(
    State(state): State<AppState>,
    headers: axum::http::HeaderMap,
    Json(req): Json<AuditLogIngestRequest>,
) -> Result<Json<AuditLogIngestResponse>, AppError> {
    check_internal_api_rate_limit(&state).await?;
    check_oracle_api_key(&state, &headers)?;

    let metadata = req.metadata.unwrap_or_else(|| serde_json::json!({}));
    let id = db::insert_audit_log(
        &state.pool,
        req.agent_id.as_deref(),
        &req.source,
        &req.event_type,
        &req.decision,
        req.reason_code.as_deref(),
        req.detail.as_deref(),
        req.intent_type.as_deref(),
        &metadata,
    )
    .await?;
    Ok(Json(AuditLogIngestResponse { id }))
}

// ---------------------------------------------------------------------------------
// BCC intent-vs-effect join (~/.claude/plans/velvet-giggling-quill.md). `intended_state_hash`
// is already written into an ALLOW row's metadata (see /v1/audit/ingest above and
// bcc_middleware/app/main.py) specifically so a later verifier can line intent up against
// effect -- this is that verifier's ingest side, finally implemented (previously referenced
// as `posttool_report.py`, which didn't exist anywhere). Deliberately a NEW, separate
// audit_log row (event_type="posttool_effect") rather than an UPDATE onto the original
// intent row -- append-only, same posture as every other audit_log write, joined by the signed
// `invocation_id` rather than by rewriting history. Reuses the database's idempotent outcome
// insertion path; this handler is the typed, purpose-built shape for integrity-sdk's
// `posttool_report.submit_effect_report` to call, same auth/rate-limit posture as
// /v1/audit/ingest.
// ---------------------------------------------------------------------------------

#[derive(Debug, Deserialize, ToSchema)]
pub struct AuditEffectRequest {
    pub agent_id: String,
    pub invocation_id: Uuid,
    pub intended_state_hash: String,
    pub effect_hash: String,
    pub matches: bool,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AuditEffectResponse {
    pub id: Uuid,
}

#[utoipa::path(
    post,
    path = "/v1/audit/effect",
    request_body = AuditEffectRequest,
    responses(
        (status = 200, description = "Effect report recorded", body = AuditEffectResponse),
    ),
    tag = "audit",
)]
pub async fn submit_audit_effect(
    State(state): State<AppState>,
    headers: axum::http::HeaderMap,
    Json(req): Json<AuditEffectRequest>,
) -> Result<Json<AuditEffectResponse>, AppError> {
    check_internal_api_rate_limit(&state).await?;
    check_oracle_api_key(&state, &headers)?;

    let metadata = serde_json::json!({
        "invocation_id": req.invocation_id,
        "intended_state_hash": req.intended_state_hash,
        "effect_hash": req.effect_hash,
        "matches": req.matches,
    });
    let decision = if req.matches { "matched" } else { "diverged" };
    let (id, payload_matches) =
        db::insert_audit_effect_idempotent(&state.pool, &req.agent_id, decision, &metadata).await?;
    if !payload_matches {
        return Err(AppError::BadRequest(format!(
            "invocation_id {} already has a different outcome",
            req.invocation_id
        )));
    }
    Ok(Json(AuditEffectResponse { id }))
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AuditEffectJoinResponse {
    pub intended_state_hash: String,
    pub rows: Vec<db::AuditEffectJoinRow>,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AuditInvocationJoinResponse {
    pub invocation_id: Uuid,
    pub rows: Vec<db::AuditEffectJoinRow>,
}

#[utoipa::path(
    get,
    path = "/v1/audit/invocation/{invocation_id}",
    params(("invocation_id" = Uuid, Path, description = "Canonical invocation UUID")),
    responses(
        (status = 200, description = "Audit rows for exactly one attempted action", body = AuditInvocationJoinResponse),
    ),
    tag = "audit",
)]
pub async fn get_audit_invocation_join(
    State(state): State<AppState>,
    Path(invocation_id): Path<Uuid>,
) -> Result<Json<AuditInvocationJoinResponse>, AppError> {
    let rows = db::get_audit_log_by_invocation_id(&state.pool, invocation_id).await?;
    Ok(Json(AuditInvocationJoinResponse {
        invocation_id,
        rows,
    }))
}

#[utoipa::path(
    get,
    path = "/v1/audit/intent/{intended_state_hash}",
    params(("intended_state_hash" = String, Path, description = "The intent commitment's intended_state_hash")),
    responses(
        (status = 200, description = "All audit_log rows sharing this intended_state_hash (the original intent row plus any posttool_effect reports)", body = AuditEffectJoinResponse),
    ),
    tag = "audit",
)]
pub async fn get_audit_intent_join(
    State(state): State<AppState>,
    Path(intended_state_hash): Path<String>,
) -> Result<Json<AuditEffectJoinResponse>, AppError> {
    let rows = db::get_audit_log_by_intended_state_hash(&state.pool, &intended_state_hash).await?;
    Ok(Json(AuditEffectJoinResponse {
        intended_state_hash,
        rows,
    }))
}

// ---------------------------------------------------------------------------------
// Anchor-event ingest (docs/design/evidence-export.md, Lever 4). bcc_middleware
// posts here after it successfully anchors an agent's Merkle sub-tree on-chain, so
// each anchored ALLOW decision can be joined to its StateAnchor transaction at
// export time. Written to its own `anchor_events` table (NOT back-filled onto the
// audit_log row) specifically so it does not depend on the decision row having
// been committed first -- see the migration header for the write-ordering race
// that motivates the JOIN design. Same best-effort, single-operator-trust posture
// as /v1/audit/ingest (see that handler's note + PRODUCTION_GAPS.md).
// ---------------------------------------------------------------------------------

#[derive(Debug, Deserialize, ToSchema)]
pub struct AnchorEventIngestRequest {
    pub agent_id: String,
    /// 0x-prefixed keccak256 Merkle leaves that were committed in this anchor tx.
    pub leaves: Vec<String>,
    /// 0x-prefixed per-agent sub-tree root anchored on-chain.
    pub root: String,
    /// On-chain StateAnchor.anchorRoot transaction hash.
    pub tx_hash: String,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AnchorEventIngestResponse {
    /// Rows inserted (leaves already recorded are skipped idempotently).
    pub recorded: u64,
}

#[utoipa::path(
    post,
    path = "/v1/audit/anchor",
    request_body = AnchorEventIngestRequest,
    responses(
        (status = 200, description = "Anchor events recorded", body = AnchorEventIngestResponse),
    ),
    tag = "audit",
)]
pub async fn ingest_anchor_events(
    State(state): State<AppState>,
    headers: axum::http::HeaderMap,
    Json(req): Json<AnchorEventIngestRequest>,
) -> Result<Json<AnchorEventIngestResponse>, AppError> {
    check_internal_api_rate_limit(&state).await?;
    check_oracle_api_key(&state, &headers)?;

    let recorded = db::insert_anchor_events(
        &state.pool,
        &req.agent_id,
        &req.leaves,
        &req.root,
        &req.tx_hash,
    )
    .await?;
    Ok(Json(AnchorEventIngestResponse { recorded }))
}

// ---------------------------------------------------------------------------------
// DID-bound Cortex memory session anchors. This is deliberately separate from
// /v1/audit/anchor: audit anchors describe Shield/BCC leaves, while these rows
// describe Cortex session Merkle roots and are keyed by an explicitly registered
// opaque profile alias.
// ---------------------------------------------------------------------------------

#[derive(Debug, Deserialize, ToSchema)]
pub struct MemoryProfileRegistrationRequest {
    pub profile_id: String,
    pub agent_id: String,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct MemoryProfileRegistrationResponse {
    pub profile_id: String,
    pub agent_id: String,
    pub registered: bool,
}

#[utoipa::path(
    post,
    path = "/v1/memory/profile",
    request_body = MemoryProfileRegistrationRequest,
    responses((status = 200, description = "Registered Cortex profile alias", body = MemoryProfileRegistrationResponse)),
    tag = "memory",
)]
pub async fn register_memory_profile(
    State(state): State<AppState>,
    headers: axum::http::HeaderMap,
    Json(req): Json<MemoryProfileRegistrationRequest>,
) -> Result<Json<MemoryProfileRegistrationResponse>, AppError> {
    check_internal_api_rate_limit(&state).await?;
    check_oracle_api_key(&state, &headers)?;
    let profile_id = req.profile_id.trim();
    let agent_id = req.agent_id.trim();
    if profile_id.is_empty() || agent_id.is_empty() {
        return Err(AppError::BadRequest("profile_id and agent_id are required".to_string()));
    }
    if db::get_agent(&state.pool, agent_id).await?.is_none() {
        return Err(AppError::AgentNotFound(agent_id.to_string()));
    }
    db::upsert_memory_profile(&state.pool, profile_id, agent_id).await?;
    if db::get_memory_profile_agent(&state.pool, profile_id).await?.as_deref() != Some(agent_id) {
        return Err(AppError::BadRequest("profile_id is already registered to a different agent".to_string()));
    }
    Ok(Json(MemoryProfileRegistrationResponse { profile_id: profile_id.to_string(), agent_id: agent_id.to_string(), registered: true }))
}

#[derive(Debug, Deserialize, ToSchema)]
pub struct MemoryAnchorRequest {
    pub profile_id: String,
    pub agent_id: String,
    pub session_id: String,
    pub root_hash: String,
    pub leaf_count: i32,
    pub idempotency_key: String,
    #[serde(default)]
    pub metadata: serde_json::Value,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct MemoryAnchorResponse {
    pub id: Uuid,
    pub profile_id: String,
    pub agent_id: String,
    pub session_id: String,
    pub root_hash: String,
    pub leaf_count: i32,
    pub anchored_at: String,
    pub idempotent: bool,
}

#[derive(Debug, Deserialize, IntoParams)]
pub struct MemoryAnchorQuery {
    pub profile_id: String,
    pub limit: Option<i64>,
}

#[utoipa::path(
    post,
    path = "/v1/memory/anchor",
    request_body = MemoryAnchorRequest,
    responses((status = 200, description = "DID-bound Cortex session anchor", body = MemoryAnchorResponse)),
    tag = "memory",
)]
pub async fn create_memory_anchor(
    State(state): State<AppState>,
    headers: axum::http::HeaderMap,
    Json(req): Json<MemoryAnchorRequest>,
) -> Result<Json<MemoryAnchorResponse>, AppError> {
    check_internal_api_rate_limit(&state).await?;
    check_oracle_api_key(&state, &headers)?;
    let profile_id = req.profile_id.trim();
    let agent_id = req.agent_id.trim();
    let session_id = req.session_id.trim();
    let root_hash = req.root_hash.trim();
    let idempotency_key = req.idempotency_key.trim();
    if [profile_id, agent_id, session_id, root_hash, idempotency_key].iter().any(|v| v.is_empty()) || req.leaf_count < 0 {
        return Err(AppError::BadRequest("profile_id, agent_id, session_id, root_hash, idempotency_key, and non-negative leaf_count are required".to_string()));
    }
    if db::get_memory_profile_agent(&state.pool, profile_id).await?.as_deref() != Some(agent_id) {
        return Err(AppError::Unauthorized);
    }
    let (row, same) = db::insert_memory_anchor(&state.pool, profile_id, agent_id, session_id, root_hash, req.leaf_count, idempotency_key, &req.metadata).await?;
    if row.agent_id != agent_id || !same {
        return Err(AppError::BadRequest("idempotency key or session already belongs to a different anchor".to_string()));
    }
    Ok(Json(MemoryAnchorResponse { id: row.id, profile_id: row.profile_id, agent_id: row.agent_id, session_id: row.session_id, root_hash: row.root_hash, leaf_count: row.leaf_count, anchored_at: row.anchored_at.to_rfc3339(), idempotent: row.idempotency_key == idempotency_key && row.id != Uuid::nil() }))
}

#[utoipa::path(
    get,
    path = "/v1/memory/anchor",
    params(MemoryAnchorQuery),
    responses((status = 200, description = "DID-bound Cortex session anchors", body = Vec<MemoryAnchorResponse>)),
    tag = "memory",
)]
pub async fn get_memory_anchors(
    State(state): State<AppState>,
    headers: axum::http::HeaderMap,
    Query(query): Query<MemoryAnchorQuery>,
) -> Result<Json<Vec<MemoryAnchorResponse>>, AppError> {
    check_internal_api_rate_limit(&state).await?;
    check_oracle_api_key(&state, &headers)?;
    let profile_id = query.profile_id.trim();
    if profile_id.is_empty() {
        return Err(AppError::BadRequest("profile_id is required".to_string()));
    }
    let rows = db::get_memory_anchors(&state.pool, profile_id, query.limit.unwrap_or(50)).await?;
    Ok(Json(rows.into_iter().map(|row| MemoryAnchorResponse { id: row.id, profile_id: row.profile_id, agent_id: row.agent_id, session_id: row.session_id, root_hash: row.root_hash, leaf_count: row.leaf_count, anchored_at: row.anchored_at.to_rfc3339(), idempotent: true }).collect()))
}

// ---------------------------------------------------------------------------------
// CORE -> Shield signed policy publication
// ---------------------------------------------------------------------------------

#[derive(Debug, Deserialize, ToSchema)]
pub struct ShieldPolicyTokenRequest {
    pub tenant_id: String,
    pub device_id: String,
    pub agent_id: String,
    pub policy: serde_json::Value,
    pub policy_version: Option<String>,
    pub ttl_seconds: Option<i64>,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct ShieldPolicyTokenResponse {
    pub token: String,
    pub issuer: String,
    pub policy_hash: String,
    pub expires_at: i64,
}

/// Issue a short-lived EdDSA JWT for the already-registered agent/device binding.
/// Shield verifies this token with the issuer public key and never accepts an
/// unsigned or browser-provided policy document.
#[utoipa::path(
    post,
    path = "/v1/shield/policy-token",
    request_body = ShieldPolicyTokenRequest,
    responses((status = 200, description = "Signed Shield policy token", body = ShieldPolicyTokenResponse)),
    tag = "shield",
)]
pub async fn create_shield_policy_token(
    State(state): State<AppState>,
    headers: axum::http::HeaderMap,
    Json(req): Json<ShieldPolicyTokenRequest>,
) -> Result<Json<ShieldPolicyTokenResponse>, AppError> {
    check_internal_api_rate_limit(&state).await?;
    check_oracle_api_key(&state, &headers)?;
    let tenant_id = req.tenant_id.trim();
    let device_id = req.device_id.trim();
    let agent_id = req.agent_id.trim();
    if tenant_id.is_empty() || device_id.is_empty() || agent_id.is_empty() || !req.policy.is_object() {
        return Err(AppError::BadRequest("tenant_id, device_id, agent_id, and object policy are required".to_string()));
    }
    if db::get_agent(&state.pool, agent_id).await?.is_none() {
        return Err(AppError::AgentNotFound(agent_id.to_string()));
    }
    let policy_bytes = crate::crypto::canonical_json_bytes(&req.policy);
    let policy_hash = format!("sha256:{}", hex::encode(Sha256::digest(&policy_bytes)));
    let now = Utc::now().timestamp();
    let ttl = req.ttl_seconds.unwrap_or(300).clamp(30, 900);
    let expires_at = now + ttl;
    let jti = Uuid::new_v4().to_string();
    let sk = crate::vc::issuer_signing_key();
    let issuer = {
        let mut prefixed = vec![0xed, 0x01];
        prefixed.extend_from_slice(sk.verifying_key().as_bytes());
        format!("did:key:z{}", bs58::encode(prefixed).into_string())
    };
    let header = serde_json::json!({"alg":"EdDSA","typ":"JWT"});
    let claims = serde_json::json!({
        "iss": issuer,
        "aud": "shield",
        "sub": agent_id,
        "tenant_id": tenant_id,
        "device_id": device_id,
        "policy": req.policy,
        "policy_version": req.policy_version.unwrap_or_else(|| format!("core-{}", now)),
        "policy_hash": policy_hash,
        "iat": now,
        "exp": expires_at,
        "jti": jti,
    });
    let encode = |value: &serde_json::Value| -> String {
        use base64::Engine;
        base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(crate::crypto::canonical_json_bytes(value))
    };
    let signing_input = format!("{}.{}", encode(&header), encode(&claims));
    use ed25519_dalek::Signer;
    use base64::Engine;
    let signature = sk.sign(signing_input.as_bytes());
    let token = format!("{}.{}", signing_input, base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(signature.to_bytes()));
    Ok(Json(ShieldPolicyTokenResponse { token, issuer, policy_hash, expires_at }))
}

/// Domain separator for the Shield observation signature. Distinct from the gate-receipt domain
/// (`core.receipts` uses `b"integrity.receipt.v1\x00"`), so a gate receipt can never be replayed as
/// an observation or vice versa. The device signs `SHIELD_OBS_DOMAIN || JCS(body)` with its DID key.
const SHIELD_OBS_DOMAIN: &[u8] = b"integrity.shield.observation.v1\x00";

/// Pure: derive the two cryptographic quantities of an observation from its raw JSON —
/// `(message_to_verify, recomputed_record_hash)`. `message` = `SHIELD_OBS_DOMAIN || JCS(body)`,
/// where `body` is the record minus `device_signature` and `record_hash`; the recomputed hash is
/// `0x` + keccak256(JCS(body + device_signature)). Returns `None` iff `raw` is not a JSON object
/// carrying a string `device_signature`. Works on the EXACT received bytes (no typed-struct
/// re-serialization), so there is no float/field JCS drift between signer and verifier.
fn observation_signing_material(raw: &serde_json::Value) -> Option<(Vec<u8>, String)> {
    let signature = raw.get("device_signature")?.as_str()?.to_owned();
    let mut body = raw.clone();
    let obj = body.as_object_mut()?;
    obj.remove("device_signature");
    obj.remove("record_hash");
    let mut message = SHIELD_OBS_DOMAIN.to_vec();
    message.extend_from_slice(&crypto::canonical_json_bytes(&body));
    body.as_object_mut()
        .expect("checked as an object above")
        .insert("device_signature".to_string(), serde_json::Value::String(signature));
    let record_hash = format!("0x{}", hex::encode(Keccak256::digest(crypto::canonical_json_bytes(&body))));
    Some((message, record_hash))
}

/// One signed, per-device-sequenced Shield witness record (reconciliation Phase 1).
///
/// WIRE CONTRACT (the Shield emitter — a separate xibalba-shield PR — MUST match this byte-for-byte;
/// mirrors the `core.receipts` chain discipline with its own domain and fields):
/// * `body` = every field below EXCEPT `device_signature` and `record_hash`.
/// * `device_signature` = ed25519( `SHIELD_OBS_DOMAIN` || JCS(`body`) ).hex(), signed with the
///   DEVICE DID's key (resolved here from `agents.ed25519_pubkey`).
/// * `record_hash` = `0x` + keccak256( JCS(`body` ∪ {`device_signature`}) ).hex() — the chain link.
/// * `prev_hash` = the predecessor record's `record_hash`; absent/null at `sequence` 0.
#[derive(Debug, Clone, Deserialize, ToSchema)]
pub struct ShieldObservationRequest {
    /// The witnessing device's DID (the signer; must be allowlisted in `SHIELD_WITNESS_DIDS`).
    pub device_id: String,
    /// Monotonic per-device counter (from 0). With `prev_hash` it forms the gap-detectable chain.
    pub sequence: i64,
    /// The OBSERVED agent this witness pertains to (never the device itself).
    pub agent_id: String,
    pub window_start: DateTime<Utc>,
    pub window_end: DateTime<Utc>,
    /// Gate-attributed trees Shield witnessed (instrumentation excluded on-device).
    pub executions_witnessed: i64,
    /// Attributed trees with no gate receipt — the full-bypass count, a subset of witnessed.
    pub executions_suppressed: i64,
    /// Attribution confidence as integer BASIS POINTS (0..=10000). Integer, not float, because it
    /// is inside the JCS-signed body (a float is the classic Python<->Rust canonicalization trap).
    pub attribution_confidence: i32,
    pub tree_fingerprint: String,
    #[serde(default)]
    pub gate_receipt_ref: Option<String>,
    #[serde(default)]
    pub prev_hash: Option<String>,
    pub record_hash: String,
    pub device_signature: String,
}

#[derive(Debug, Clone, Serialize, ToSchema)]
pub struct ShieldObservationResponse {
    /// true = a new row was stored; false = an idempotent replay of an already-stored record.
    pub accepted: bool,
    pub sequence: i64,
    pub record_hash: String,
}

/// `POST /v1/shield/observation` — ingest one signed Shield witness record (reconciliation Phase 1).
///
/// Fail-closed auth (INTERFACE_CONTRACT.md §6.10 guardrail: an unauthenticated ingest would let
/// anyone forge suppression against any agent):
/// 1. The device DID must be explicitly allowlisted (`SHIELD_WITNESS_DIDS`); empty allowlist
///    rejects every submitter.
/// 2. A device may not witness ITSELF as the observed agent (`device_id != agent_id`).
/// 3. The `device_signature` must verify over `SHIELD_OBS_DOMAIN || JCS(body)` with the device
///    DID's registered `ed25519_pubkey` — so the agent cannot forge "nothing was witnessed".
/// 4. The claimed `record_hash` must equal the Oracle's own keccak256 of the signed record (binds
///    the counts to the signature), and `prev_hash` must match the predecessor's `record_hash`
///    when that row exists (fork detection; out-of-order delivery is allowed — the read-side
///    contiguity/boundary check handles gaps).
///
/// Idempotent on `(device_id, sequence)`: a byte-identical replay returns 200 `accepted=false`;
/// a same-key record with a DIFFERENT `record_hash` is equivocation → 409.
#[utoipa::path(
    post,
    path = "/v1/shield/observation",
    request_body = ShieldObservationRequest,
    responses((status = 200, description = "Observation accepted or idempotent replay", body = ShieldObservationResponse)),
    tag = "shield",
)]
pub async fn ingest_shield_observation(
    State(state): State<AppState>,
    Json(raw): Json<serde_json::Value>,
) -> Result<Json<ShieldObservationResponse>, AppError> {
    check_internal_api_rate_limit(&state).await?;

    let req: ShieldObservationRequest = serde_json::from_value(raw.clone())
        .map_err(|e| AppError::BadRequest(format!("malformed shield observation: {e}")))?;

    let device_id = req.device_id.trim();
    let agent_id = req.agent_id.trim();
    let tree_fingerprint = req.tree_fingerprint.trim();
    if device_id.is_empty() || agent_id.is_empty() || tree_fingerprint.is_empty() || req.record_hash.trim().is_empty() {
        return Err(AppError::BadRequest(
            "device_id, agent_id, tree_fingerprint, and record_hash are required".to_string(),
        ));
    }
    // Structural guardrails, mirroring the table CHECKs but rejected early with a clear message.
    if req.sequence < 0 {
        return Err(AppError::BadRequest("sequence must be >= 0".to_string()));
    }
    if req.executions_witnessed < 0
        || req.executions_suppressed < 0
        || req.executions_suppressed > req.executions_witnessed
    {
        return Err(AppError::BadRequest("executions_suppressed must be within 0..=executions_witnessed".to_string()));
    }
    if !(0..=10000).contains(&req.attribution_confidence) {
        return Err(AppError::BadRequest("attribution_confidence must be basis points in 0..=10000".to_string()));
    }
    if req.window_end < req.window_start {
        return Err(AppError::BadRequest("window_end must be >= window_start".to_string()));
    }

    // --- Witness authority (a witness cannot forge suppression against an agent) ---
    if device_id == agent_id {
        return Err(AppError::BadRequest(
            "a device may not submit an observation about itself as the observed agent".to_string(),
        ));
    }
    if !state.config.shield_witness_dids.contains(device_id) {
        // Not an authorized Shield witness (or the allowlist is empty = fail-closed).
        return Err(AppError::Unauthorized);
    }

    // --- Signature verification over `SHIELD_OBS_DOMAIN || JCS(body)` ---
    // Verify over the exact bytes the device serialized: strip the derived/authenticating fields
    // from the raw JSON and JCS the remainder, rather than re-serializing a typed struct (which can
    // subtly change float/field byte representation — the same reason the telemetry path does this).
    let (message, computed_hash) = observation_signing_material(&raw).ok_or_else(|| {
        AppError::BadRequest("observation must be a JSON object with a device_signature".to_string())
    })?;

    let device = db::get_agent(&state.pool, device_id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(device_id.to_string()))?;
    let ed25519_hex = device.ed25519_pubkey.as_ref().map(hex::encode);
    let methods = AgentVerificationMethods {
        ed25519_pubkey_hex: ed25519_hex.as_deref(),
        // A device witness authenticates with its DID Ed25519 key only, never an eth address.
        eth_address_hex: None,
    };
    if !crypto::verify_agent_signature(&message, &req.device_signature, &methods)? {
        return Err(AppError::Unauthorized);
    }

    // record_hash binds the witnessed/suppressed counts to the signature: the client's claim must
    // equal the Oracle's own keccak256 of the signed record. A tampered count changes the hash.
    if computed_hash != req.record_hash {
        return Err(AppError::BadRequest("record_hash does not match the signed record".to_string()));
    }

    // --- prev_hash chain (fork detection; out-of-order delivery allowed) ---
    if req.sequence == 0 {
        if req.prev_hash.is_some() {
            return Err(AppError::BadRequest("sequence 0 must not carry a prev_hash".to_string()));
        }
    } else if let Some(predecessor) =
        db::shield_observation_record_hash(&state.pool, device_id, req.sequence - 1).await?
    {
        if req.prev_hash.as_deref() != Some(predecessor.as_str()) {
            return Err(AppError::BadRequest(
                "prev_hash does not match the predecessor record's record_hash".to_string(),
            ));
        }
    }

    // --- Idempotency / equivocation on (device_id, sequence) ---
    if let Some(existing) = db::shield_observation_record_hash(&state.pool, device_id, req.sequence).await? {
        if existing == req.record_hash {
            return Ok(Json(ShieldObservationResponse {
                accepted: false,
                sequence: req.sequence,
                record_hash: req.record_hash,
            }));
        }
        return Err(AppError::WitnessEquivocation {
            device_id: device_id.to_string(),
            sequence: req.sequence,
        });
    }

    let inserted = db::insert_shield_observation(
        &state.pool,
        &db::ShieldObservationInsert {
            device_id,
            sequence: req.sequence,
            agent_id,
            window_start: req.window_start,
            window_end: req.window_end,
            executions_witnessed: req.executions_witnessed,
            executions_suppressed: req.executions_suppressed,
            attribution_confidence: req.attribution_confidence,
            tree_fingerprint,
            gate_receipt_ref: req.gate_receipt_ref.as_deref(),
            record_hash: &req.record_hash,
            prev_hash: req.prev_hash.as_deref(),
            device_signature: &req.device_signature,
        },
    )
    .await?;

    // The existence check above can lose a race: a concurrent writer may have inserted this
    // (device_id, sequence) in between, so `ON CONFLICT DO NOTHING` made this a no-op. Re-read to
    // tell an idempotent replay (same hash) from an equivocating fork (different hash) — otherwise
    // the loser of the race would be reported as an accepted replay.
    if !inserted {
        if let Some(stored) = db::shield_observation_record_hash(&state.pool, device_id, req.sequence).await? {
            if stored != req.record_hash {
                return Err(AppError::WitnessEquivocation {
                    device_id: device_id.to_string(),
                    sequence: req.sequence,
                });
            }
        }
    }

    Ok(Json(ShieldObservationResponse {
        accepted: inserted,
        sequence: req.sequence,
        record_hash: req.record_hash,
    }))
}

#[cfg(test)]
mod shield_observation_crypto_tests {
    use super::*;
    use ed25519_dalek::{Signer, SigningKey};
    use serde_json::json;

    /// Build a correctly signed observation record and return it with the signer's pubkey hex.
    fn signed_observation() -> (serde_json::Value, String) {
        let sk = SigningKey::from_bytes(&[7u8; 32]);
        let pk_hex = hex::encode(sk.verifying_key().as_bytes());
        let body = json!({
            "device_id": "did:integrity:shield-dev-1",
            "sequence": 0,
            "agent_id": "did:integrity:observed-agent",
            "window_start": "2026-11-08T00:00:00Z",
            "window_end": "2026-11-08T00:05:00Z",
            "executions_witnessed": 5,
            "executions_suppressed": 2,
            "attribution_confidence": 9500,
            "tree_fingerprint": "sha256:fp",
            "gate_receipt_ref": null,
            "prev_hash": null,
        });
        let mut message = SHIELD_OBS_DOMAIN.to_vec();
        message.extend_from_slice(&crypto::canonical_json_bytes(&body));
        let sig_hex = hex::encode(sk.sign(&message).to_bytes());
        let mut record = body;
        let obj = record.as_object_mut().unwrap();
        obj.insert("device_signature".to_string(), json!(sig_hex));
        let record_hash = format!("0x{}", hex::encode(Keccak256::digest(crypto::canonical_json_bytes(&record))));
        record.as_object_mut().unwrap().insert("record_hash".to_string(), json!(record_hash));
        (record, pk_hex)
    }

    fn verifies(raw: &serde_json::Value, pk_hex: &str) -> bool {
        let (message, _) = observation_signing_material(raw).expect("object with signature");
        let sig = raw["device_signature"].as_str().unwrap();
        let methods = AgentVerificationMethods { ed25519_pubkey_hex: Some(pk_hex), eth_address_hex: None };
        crypto::verify_agent_signature(&message, sig, &methods).unwrap()
    }

    #[test]
    fn valid_observation_verifies_and_hash_matches() {
        let (raw, pk_hex) = signed_observation();
        let (_, computed_hash) = observation_signing_material(&raw).unwrap();
        assert!(verifies(&raw, &pk_hex), "a correctly signed record verifies");
        assert_eq!(
            computed_hash,
            raw["record_hash"].as_str().unwrap(),
            "the Oracle recomputes the same record_hash the signer did"
        );
    }

    #[test]
    fn tampered_count_fails_both_signature_and_hash() {
        let (orig, pk_hex) = signed_observation();
        let mut raw = orig.clone();
        // Flip suppressed 2 -> 0 AFTER signing (a bypasser hiding its own suppression).
        raw.as_object_mut().unwrap().insert("executions_suppressed".to_string(), json!(0));
        assert!(!verifies(&raw, &pk_hex), "a tampered count must fail signature verification");
        let (_, computed) = observation_signing_material(&raw).unwrap();
        assert_ne!(
            computed,
            orig["record_hash"].as_str().unwrap(),
            "a tampered count also changes the recomputed record_hash"
        );
    }

    #[test]
    fn wrong_key_is_rejected() {
        let (raw, _) = signed_observation();
        let other = SigningKey::from_bytes(&[9u8; 32]);
        let other_pk = hex::encode(other.verifying_key().as_bytes());
        assert!(!verifies(&raw, &other_pk), "a different device's key must not verify the signature");
    }

    #[test]
    fn signature_without_the_domain_separator_is_rejected() {
        // Sign JCS(body) with NO SHIELD_OBS_DOMAIN prefix (e.g. a replayed gate-receipt-style
        // signature): the Oracle verifies over DOMAIN || JCS(body), so it must not validate.
        let sk = SigningKey::from_bytes(&[11u8; 32]);
        let pk_hex = hex::encode(sk.verifying_key().as_bytes());
        let body = json!({
            "device_id": "d", "sequence": 0, "agent_id": "a",
            "executions_witnessed": 1, "executions_suppressed": 0,
        });
        let wrong_sig = hex::encode(sk.sign(&crypto::canonical_json_bytes(&body)).to_bytes());
        let mut record = body;
        record.as_object_mut().unwrap().insert("device_signature".to_string(), json!(wrong_sig));
        assert!(
            !verifies(&record, &pk_hex),
            "a signature not bound to SHIELD_OBS_DOMAIN must be rejected"
        );
    }
}

// Provenance: an agent's on-chain-anchored history (Class B, docs/design/
// dashboard-wiring.md). Reuses anchor_events + audit_log -- no chain call.
#[derive(Debug, Clone, Serialize, ToSchema)]
pub struct ProvenanceEntryDto {
    pub id: String,
    pub agent_id: String,
    /// The committed intent type (the "action"), when the anchored leaf joins to
    /// an audit_log decision row.
    pub intent_type: Option<String>,
    /// 0x keccak Merkle leaf of the committed intent (the provenance input hash).
    pub leaf: String,
    /// 0x per-agent StateAnchor root the leaf was committed under.
    pub root: String,
    /// On-chain StateAnchor.anchorRoot transaction hash.
    pub tx_hash: String,
    /// The policy decision that produced the leaf (allow / shadow_deny / …), if joined.
    pub decision: Option<String>,
    pub anchored_at: String,
    pub created_at: Option<String>,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/provenance",
    params(("id" = String, Path, description = "Agent DID")),
    responses(
        (status = 200, description = "The agent's on-chain-anchored provenance chain", body = Vec<ProvenanceEntryDto>),
    ),
    tag = "audit",
)]
pub async fn get_provenance(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<Vec<ProvenanceEntryDto>>, AppError> {
    let rows = db::get_agent_provenance(&state.pool, &id, 100).await?;
    let entries = rows
        .into_iter()
        .map(|r| ProvenanceEntryDto {
            id: r.id.to_string(),
            agent_id: r.agent_id,
            intent_type: r.intent_type,
            leaf: r.leaf,
            root: r.root,
            tx_hash: r.tx_hash,
            decision: r.decision,
            anchored_at: r.anchored_at.to_rfc3339(),
            created_at: r.created_at.map(|t| t.to_rfc3339()),
        })
        .collect();
    Ok(Json(entries))
}

#[derive(Debug, Serialize, ToSchema)]
pub struct BaaDto {
    pub address: String,
    pub covered_entity: String,
    pub business_associate: String,
    pub agreement_hash: String,
    /// Decimal string, uint256 wei of $ITK (SmartBAA.requiredCollateral).
    pub required_collateral: String,
    /// SmartBAA.Status: Proposed | Active | Disputed | Terminated.
    pub status: String,
}

/// Issues a signed W3C Verifiable Credential (AgentIntegrityCredential) for the agent's
/// current AIS + verification tier. Real Ed25519 proof via the oracle's issuer key — see
/// `crate::vc`. Returned as a raw JSON-LD credential (no fixed ToSchema, so no utoipa doc).
pub async fn get_agent_vc(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<serde_json::Value>, AppError> {
    let ais = compute_ais_for_agent(&state, &id).await?;
    let tier = db::get_agent(&state.pool, &id)
        .await?
        .map(|a| a.verification_tier)
        .unwrap_or(0);
    Ok(Json(crate::vc::issue_vc(&id, ais.ais.round() as i64, tier)))
}

/// Network-wide model/provider stability benchmark (aggregated telemetry per model).
#[derive(Debug, Serialize, ToSchema)]
pub struct BenchmarkDto {
    pub model_name: String,
    pub provider_name: String,
    /// Simulated AIS on the 0-1000 scale from this model's stability + grounding.
    pub simulated_ais: i64,
    /// Behavioral stability in [0,1] = exp(-1.5 * avg_variance^2) (mirrors the entropy score).
    pub stability_metric: f64,
    /// Average grounding (HGI) in [0,1].
    pub grounding_metric: f64,
    pub sample_count: i64,
}

fn provider_for(model: &str) -> &'static str {
    let m = model.to_lowercase();
    if m.contains("claude")
        || m.contains("opus")
        || m.contains("sonnet")
        || m.contains("haiku")
        || m.contains("fable")
    {
        "Anthropic"
    } else if m.contains("gpt") || m.starts_with("o1") || m.starts_with("o3") {
        "OpenAI"
    } else if m.contains("gemini") {
        "Google"
    } else if m.contains("llama") {
        "Meta"
    } else if m.contains("mistral") {
        "Mistral"
    } else {
        "Unknown"
    }
}

#[utoipa::path(
    get,
    path = "/v1/benchmarks",
    responses((status = 200, description = "Model/provider stability benchmarks (network-wide telemetry aggregate)", body = Vec<BenchmarkDto>)),
    tag = "ais",
)]
pub async fn get_benchmarks(
    State(state): State<AppState>,
) -> Result<Json<Vec<BenchmarkDto>>, AppError> {
    let rows = db::benchmark_by_model(&state.pool).await?;
    let dtos = rows
        .into_iter()
        .map(|(model, avg_var, avg_ground, n)| {
            let stability = (-1.5 * avg_var * avg_var).exp().clamp(0.0, 1.0);
            let grounding = avg_ground.clamp(0.0, 1.0);
            BenchmarkDto {
                provider_name: provider_for(&model).to_string(),
                model_name: model,
                simulated_ais: ((stability * 500.0) + (grounding * 500.0)) as i64,
                stability_metric: stability,
                grounding_metric: grounding,
                sample_count: n,
            }
        })
        .collect();
    Ok(Json(dtos))
}

fn baa_status_str(s: u8) -> &'static str {
    match s {
        0 => "Proposed",
        1 => "Active",
        2 => "Disputed",
        3 => "Terminated",
        _ => "Unknown",
    }
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/baas",
    params(("id" = String, Path, description = "Agent DID")),
    responses((status = 200, description = "SmartBAA agreements where this agent is the business associate", body = Vec<BaaDto>)),
    tag = "health",
)]
pub async fn get_agent_baas(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<Vec<BaaDto>>, AppError> {
    let factory =
        state
            .chain
            .smart_baa_factory()
            .ok_or(crate::chain::ChainError::MissingSingleton(
                "SmartBAAFactory",
            ))?;
    let record = state.chain.resolve_primitives_by_did(&id).await?;
    let baas = state
        .chain
        .read_baas_for_agent(factory, record.primitives.sovereign_agent)
        .await?;
    let dtos = baas
        .into_iter()
        .map(|b| BaaDto {
            address: format!("{:#x}", b.address),
            covered_entity: format!("{:#x}", b.covered_entity),
            business_associate: format!("{:#x}", b.business_associate),
            agreement_hash: format!("{:#x}", b.agreement_hash),
            required_collateral: b.required_collateral.to_string(),
            status: baa_status_str(b.status).to_string(),
        })
        .collect();
    Ok(Json(dtos))
}

// ---- XNS (XibalbaNameService) read endpoints -------------------------------------------
// Handle→SovereignAgent and SovereignAgent→primary-handle resolution, read live from the
// deployed XibalbaNameService singleton. Returns 400 (MissingSingleton) until the contract is
// deployed and wired into deployments.*.json — an honest "not yet deployed", not a mock.

#[derive(Debug, Deserialize, utoipa::IntoParams)]
pub struct XnsResolveQuery {
    /// Human-readable handle to resolve (without a leading @), e.g. "atlas".
    pub handle: String,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct XnsResolveDto {
    pub handle: String,
    /// SovereignAgent address the handle points at, or null if unregistered.
    pub sovereign_agent: Option<String>,
    /// DID (did:integrity:<sovereign_agent>) when a reverse mapping exists in the oracle DB.
    pub did: Option<String>,
}

#[utoipa::path(
    get,
    path = "/v1/xns/resolve",
    params(XnsResolveQuery),
    responses((status = 200, description = "Resolve an XNS handle to its SovereignAgent", body = XnsResolveDto)),
    tag = "identity",
)]
pub async fn get_xns_resolve(
    State(state): State<AppState>,
    Query(q): Query<XnsResolveQuery>,
) -> Result<Json<XnsResolveDto>, AppError> {
    let xns =
        state
            .chain
            .xibalba_name_service()
            .ok_or(crate::chain::ChainError::MissingSingleton(
                "XibalbaNameService",
            ))?;
    let handle = q.handle.trim_start_matches('@').to_string();
    let addr = state.chain.resolve_handle(xns, &handle).await?;
    let sovereign_agent = if addr.is_zero() {
        None
    } else {
        Some(format!("{addr:#x}"))
    };
    // Reverse the SovereignAgent to a known DID via the oracle DB (best-effort).
    let did = match &sovereign_agent {
        Some(sa) => {
            db::did_by_sovereign_agent_on_chain(
                &state.pool,
                sa,
                state.chain.chain_id() as i64,
            )
            .await?
        }
        None => None,
    };
    Ok(Json(XnsResolveDto {
        handle,
        sovereign_agent,
        did,
    }))
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AgentHandleDto {
    pub did: String,
    /// Primary handle registered for this agent's SovereignAgent, or null if none.
    pub handle: Option<String>,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/handle",
    params(("id" = String, Path, description = "Agent DID")),
    responses((status = 200, description = "Primary XNS handle for the agent", body = AgentHandleDto)),
    tag = "identity",
)]
pub async fn get_agent_handle(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<AgentHandleDto>, AppError> {
    let xns =
        state
            .chain
            .xibalba_name_service()
            .ok_or(crate::chain::ChainError::MissingSingleton(
                "XibalbaNameService",
            ))?;
    let record = state.chain.resolve_primitives_by_did(&id).await?;
    let handle = state
        .chain
        .primary_handle(xns, record.primitives.sovereign_agent)
        .await?;
    let handle = if handle.is_empty() {
        None
    } else {
        Some(handle)
    };
    Ok(Json(AgentHandleDto { did: id, handle }))
}

// ---- Governance read endpoint ----------------------------------------------------------
// Live enumeration of IntegrityGovernance proposals. Returns 400 (MissingSingleton) until the
// contract is deployed and wired into deployments.*.json — an honest "governance not live yet",
// never a fabricated proposal list.

/// Real "shadow AI" discovery (Shield vertical): DIDs the oracle has telemetry/policy
/// evidence for (`otel_spans`, `audit_log`) but that never registered via
/// `POST /v1/agent/register`. See `db::list_unregistered_agents`'s doc comment for why
/// this is the correctly-scoped, zero-new-infra version of this feature rather than
/// literal network/process scanning (out of scope for a web app regardless).
#[derive(Debug, Clone, Serialize, ToSchema)]
pub struct UnregisteredAgentDto {
    pub agent_id: String,
    /// "otel" | "audit_log" — which table this DID was first observed in.
    pub source: String,
    pub first_seen: String,
}

#[utoipa::path(
    get,
    path = "/v1/shield/unregistered-agents",
    responses(
        (status = 200, description = "DIDs with telemetry/audit evidence but no agent registration", body = Vec<UnregisteredAgentDto>),
    ),
    tag = "audit",
)]
pub async fn get_unregistered_agents(
    State(state): State<AppState>,
) -> Result<Json<Vec<UnregisteredAgentDto>>, AppError> {
    let rows = db::list_unregistered_agents(&state.pool).await?;
    Ok(Json(
        rows.into_iter()
            .map(|r| UnregisteredAgentDto {
                agent_id: r.agent_id,
                source: r.source,
                first_seen: r.first_seen.to_rfc3339(),
            })
            .collect(),
    ))
}

#[derive(Debug, Clone, Serialize, ToSchema)]
pub struct AuditLogEntryDto {
    pub id: String,
    pub agent_id: Option<String>,
    pub source: String,
    pub event_type: String,
    pub decision: String,
    pub reason_code: Option<String>,
    pub detail: Option<String>,
    pub created_at: String,
    // Evidence-export linkage (docs/design/evidence-export.md): for an ALLOW
    // decision whose Merkle leaf has been anchored on-chain, these carry the
    // per-agent StateAnchor root + transaction that committed it (LEFT JOINed
    // from `anchor_events` on `metadata->>'leaf'`). Absent for un-anchored or
    // non-BCC rows. Omitted from JSON when null so existing consumers are
    // unaffected.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub anchor_root: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub anchor_tx_hash: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub anchored_at: Option<String>,
}

#[derive(Debug, Deserialize)]
pub struct AuditLogQuery {
    #[serde(default)]
    pub agent_id: Option<String>,
    #[serde(default)]
    pub limit: Option<i64>,
}

/// Merges three real event streams into one time-ordered feed -- the genuine
/// "everything logged" table a manual-debugging view needs, not just policy
/// decisions: `audit_log` (BCC intercept decisions -- the only source with an
/// explicit allow/deny verdict), `telemetry_events` (SDK-submitted telemetry,
/// surfaced as "flagged"/"recorded" so a compliance operator sees
/// signature-verified-but-suspicious submissions alongside policy denials),
/// and `otel_spans` (every real span, flat, `decision` repurposed as the
/// span's own real status_code). Merged in Rust rather than a single SQL
/// UNION because the three source tables don't share a column shape and
/// coercing them into one query would obscure more than it saves — see each
/// table's own migration for why they're separate to begin with. The
/// telemetry_events and otel_spans sides only mix in when `agent_id` is
/// given: neither table has an existing "recent across all agents" query
/// (both underlying db:: functions are always agent-scoped), so the global
/// feed (no agent_id) is audit_log only rather than paying for a new
/// unscoped scan just for this one aggregate view.
#[utoipa::path(
    get,
    path = "/v1/audit-log",
    params(
        ("agent_id" = Option<String>, Query, description = "Filter to one agent's DID; omit for the global feed"),
        ("limit" = Option<i64>, Query, description = "Max entries per source table before merging (default 100)"),
    ),
    responses(
        (status = 200, description = "Real, time-ordered log merging BCC decisions, SDK telemetry, and OTel spans", body = Vec<AuditLogEntryDto>),
    ),
    tag = "audit",
)]
pub async fn get_audit_log(
    State(state): State<AppState>,
    Query(query): Query<AuditLogQuery>,
) -> Result<Json<Vec<AuditLogEntryDto>>, AppError> {
    let limit = query.limit.unwrap_or(100).clamp(1, 500);
    let agent_id = query.agent_id.as_deref();

    let decisions = db::get_recent_audit_log(&state.pool, agent_id, limit).await?;
    let mut entries: Vec<AuditLogEntryDto> = decisions
        .into_iter()
        .map(|r| AuditLogEntryDto {
            id: r.id.to_string(),
            agent_id: r.agent_id,
            source: r.source,
            event_type: r.event_type,
            decision: r.decision,
            reason_code: r.reason_code,
            detail: r.detail,
            created_at: r.created_at.to_rfc3339(),
            anchor_root: r.anchor_root,
            anchor_tx_hash: r.anchor_tx_hash,
            anchored_at: r.anchored_at.map(|t| t.to_rfc3339()),
        })
        .collect();

    if let Some(aid) = agent_id {
        let telemetry = db::get_recent_telemetry(&state.pool, aid, limit).await?;
        entries.extend(telemetry.into_iter().map(|e| AuditLogEntryDto {
            id: e.id.to_string(),
            agent_id: Some(e.agent_id),
            source: "sdk_telemetry".to_string(),
            event_type: "telemetry_event".to_string(),
            decision: if e.flagged {
                "flagged".to_string()
            } else {
                "recorded".to_string()
            },
            reason_code: None,
            detail: Some(format!(
                "nonce={} performance_variance={:.3} hgi_raw={:.3} zk_verified={}",
                e.nonce, e.performance_variance, e.hgi_raw, e.zk_verified
            )),
            created_at: e.created_at.to_rfc3339(),
            anchor_root: None,
            anchor_tx_hash: None,
            anchored_at: None,
        }));

        // Third real source: OTel spans, flat (not trace-tree-grouped) --
        // makes this the genuine "everything logged for this agent" feed a
        // manual-debugging table needs, not just policy decisions and
        // telemetry submissions. `decision` here isn't an authorization
        // verdict (spans don't have one) -- it's the span's own real
        // `status_code` (STATUS_CODE_OK/ERROR/UNSET), which is the closest
        // real analog: did this unit of work report success or failure.
        let spans = db::get_recent_spans_flat(&state.pool, aid, limit).await?;
        entries.extend(spans.into_iter().map(|s| {
            let duration_ms = (s.end_time - s.start_time).num_milliseconds();
            AuditLogEntryDto {
                id: s.id.to_string(),
                agent_id: Some(s.agent_id),
                source: "otel_span".to_string(),
                event_type: s.name,
                decision: s.status_code,
                reason_code: s.parent_span_id,
                detail: Some(format!(
                    "trace_id={} duration_ms={}",
                    s.trace_id, duration_ms
                )),
                created_at: s.created_at.to_rfc3339(),
                anchor_root: None,
                anchor_tx_hash: None,
                anchored_at: None,
            }
        }));
    }

    entries.sort_by(|a, b| b.created_at.cmp(&a.created_at));
    entries.truncate(limit as usize);
    Ok(Json(entries))
}

// ---------------------------------------------------------------------------------
// Historical/bucketed endpoints (PRODUCTION_GAPS.md §1 items 2-3): AIS trend,
// telemetry volume, OTLP span volume — the Finance/Intelligence/SdkTelemetry pages'
// chart data source, backed by migration 0004's `time_bucket` queries.
// ---------------------------------------------------------------------------------

#[derive(Debug, Deserialize)]
pub struct HistoryQuery {
    #[serde(default)]
    pub bucket: Option<String>,
    #[serde(default)]
    pub since: Option<chrono::DateTime<Utc>>,
}

/// Restricts the `bucket` query param to a fixed allowlist before it's bound into a
/// `time_bucket($1::interval, ...)` query. Binding (not string-formatting) already
/// rules out SQL injection, but the allowlist keeps the accepted values meaningful for
/// callers and gives a real 400 on typos rather than a confusing Postgres interval
/// parse error surfacing as a 500.
fn parse_bucket_interval(raw: Option<&str>) -> Result<&'static str, AppError> {
    Ok(match raw.unwrap_or("1h") {
        "5m" => "5 minutes",
        "15m" => "15 minutes",
        "1h" => "1 hour",
        "6h" => "6 hours",
        "1d" => "1 day",
        "1w" => "1 week",
        other => {
            return Err(AppError::BadRequest(format!(
                "unsupported bucket '{other}', expected one of: 5m, 15m, 1h, 6h, 1d, 1w"
            )));
        }
    })
}

/// Default lookback window when `since` isn't given: 7 days, distinct from
/// `compute_ais_for_agent`'s 30-day (`AIS_REPORTING_PERIOD_DAYS`) scoring window — the
/// two are read for different purposes (a chart's default view vs. the score itself)
/// and don't need to share a constant.
// ---------------------------------------------------------------------------------
// GET /v1/agent/{id}/usage  +  /v1/agent/{id}/events  — vendor OTLP telemetry readback
// ---------------------------------------------------------------------------------

/// Token and cost rollup for an agent, from the OTLP metrics receiver (`otel_metrics`).
///
/// `tokens` is keyed by the emitter's token `type` attribute, so Claude Code yields
/// `input` / `output` / `cacheRead` / `cacheCreation` — the breakdown the signed telemetry
/// path cannot supply, since providers report cache and reasoning tokens only in their own
/// usage objects.
#[derive(Debug, Serialize, ToSchema)]
pub struct AgentUsageDto {
    pub agent_id: String,
    /// token type -> summed count over the window.
    pub tokens: std::collections::BTreeMap<String, f64>,
    pub total_tokens: f64,
    /// model -> summed reported cost in USD.
    pub cost_usd_by_model: std::collections::BTreeMap<String, f64>,
    pub total_cost_usd: f64,
    /// Always `"unsigned_vendor"`. This data arrives over the UNAUTHENTICATED OTLP port and
    /// carries no agent signature, so it is deliberately NOT an AIS input — it is reported
    /// here for observability and for cross-checking what an agent signs against what its
    /// runtime reports. Surfaced in the response so a consumer cannot mistake it for
    /// agent-attested evidence.
    pub evidence_tier: String,
    pub since: chrono::DateTime<Utc>,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/usage",
    params(("id" = String, Path, description = "Agent DID")),
    responses((status = 200, description = "Token/cost rollup from vendor OTLP metrics", body = AgentUsageDto)),
    tag = "telemetry",
)]
pub async fn get_agent_usage(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Query(query): Query<HistoryQuery>,
) -> Result<Json<AgentUsageDto>, AppError> {
    let since = query.since.unwrap_or_else(default_history_since);

    let tokens: std::collections::BTreeMap<String, f64> =
        db::agent_token_usage(&state.pool, &id, since)
            .await?
            .into_iter()
            .collect();
    let cost_usd_by_model: std::collections::BTreeMap<String, f64> =
        db::agent_cost_usage(&state.pool, &id, since)
            .await?
            .into_iter()
            .collect();

    // Normalize negative zero: summing an empty set can yield -0.0, which serializes as
    // "-0.0" and renders as "-0.0000" in a cost field. `-0.0 == 0.0` is true, so this
    // comparison catches it without special-casing the sign bit.
    fn no_neg_zero(v: f64) -> f64 {
        if v == 0.0 { 0.0 } else { v }
    }

    Ok(Json(AgentUsageDto {
        agent_id: id,
        total_tokens: no_neg_zero(tokens.values().sum()),
        total_cost_usd: no_neg_zero(cost_usd_by_model.values().sum()),
        tokens,
        cost_usd_by_model,
        evidence_tier: crate::otlp::EVIDENCE_TIER_UNSIGNED_VENDOR.to_string(),
        since,
    }))
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AgentEventDto {
    pub event_name: Option<String>,
    pub severity_text: Option<String>,
    pub body: Option<String>,
    pub attributes: serde_json::Value,
    pub trace_id: Option<String>,
    pub span_id: Option<String>,
    pub time: chrono::DateTime<Utc>,
    pub evidence_tier: String,
}

#[derive(Debug, Deserialize, ToSchema, utoipa::IntoParams)]
pub struct EventsQuery {
    #[serde(default)]
    pub limit: Option<i64>,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/events",
    params(("id" = String, Path, description = "Agent DID")),
    responses((status = 200, description = "Recent structured events from vendor OTLP logs", body = Vec<AgentEventDto>)),
    tag = "telemetry",
)]
pub async fn get_agent_events(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Query(query): Query<EventsQuery>,
) -> Result<Json<Vec<AgentEventDto>>, AppError> {
    // Clamped, not merely defaulted: an unbounded `limit` on a hypertable scan is a trivial
    // way to make this endpoint expensive from outside.
    let limit = query.limit.unwrap_or(100).clamp(1, 500);

    let rows = db::recent_otel_logs(&state.pool, &id, limit).await?;
    Ok(Json(
        rows.into_iter()
            .map(|r| AgentEventDto {
                event_name: r.event_name,
                severity_text: r.severity_text,
                body: r.body,
                attributes: r.attributes,
                trace_id: r.trace_id,
                span_id: r.span_id,
                time: r.time,
                evidence_tier: crate::otlp::EVIDENCE_TIER_UNSIGNED_VENDOR.to_string(),
            })
            .collect(),
    ))
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AxisZeroCount {
    pub axis: String,
    pub count: i64,
}

#[derive(Debug, Deserialize, ToSchema, utoipa::IntoParams)]
pub struct ZeroAxisQuery {
    #[serde(default)]
    pub days: Option<i64>,
}

/// Counts fail-closed AIS axes observed for an agent in the requested window.
#[utoipa::path(
    get,
    path = "/v1/agent/{id}/ais/zero-axis",
    params(("id" = String, Path, description = "agent identifier"), ("days" = Option<i64>, Query, description = "lookback window, default 30 days")),
    responses((status = 200, body = [AxisZeroCount])),
    tag = "telemetry",
)]
pub async fn get_ais_zero_axis_counts(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Query(query): Query<ZeroAxisQuery>,
) -> Result<Json<Vec<AxisZeroCount>>, AppError> {
    let days = query.days.unwrap_or(30).clamp(1, 365);
    let since = Utc::now() - chrono::Duration::days(days);
    let rows = db::count_ais_axis_zeroes(&state.pool, &id, since).await?;
    Ok(Json(rows.into_iter().map(|(axis, count)| AxisZeroCount { axis, count }).collect()))
}

fn default_history_since() -> chrono::DateTime<Utc> {
    Utc::now() - chrono::Duration::days(7)
}

#[derive(Debug, Serialize, ToSchema)]
pub struct AisHistoryPoint {
    pub bucket_start: chrono::DateTime<Utc>,
    pub ais: f64,
    pub entropy: f64,
    pub grounding: f64,
    pub sacrifice: f64,
    /// `null` for a bucket with no evidence-backed compliance verdict.
    pub compliance: Option<f64>,
    pub zk_boost: f64,
    pub event_count: i64,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/ais/history",
    params(
        ("id" = String, Path, description = "Agent DID"),
        ("bucket" = Option<String>, Query, description = "One of: 5m, 15m, 1h, 6h, 1d, 1w (default 1h)"),
        ("since" = Option<String>, Query, description = "RFC3339 timestamp; default now - 7 days"),
    ),
    responses(
        (status = 200, description = "AIS trend, bucketed", body = Vec<AisHistoryPoint>),
        (status = 400, description = "Unsupported bucket value"),
        (status = 404, description = "Agent not found"),
    ),
    tag = "ais",
)]
pub async fn get_ais_history(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Query(query): Query<HistoryQuery>,
) -> Result<Json<Vec<AisHistoryPoint>>, AppError> {
    let agent = db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    // Match live AIS: historical points use the expiry-aware effective tier.
    let tier = db::effective_verification_tier(&state.pool, &id, agent.verification_tier).await?;

    let bucket = parse_bucket_interval(query.bucket.as_deref())?;
    let since = query.since.unwrap_or_else(default_history_since);

    let buckets = db::ais_history_buckets(&state.pool, &id, bucket, since).await?;
    let points = buckets
        .into_iter()
        .map(|b| {
            // Same unobserved-axis rule as live AIS, decided per bucket.
            let WindowAxes { weights, compliance_observed: bucket_observed, .. } = ais_weights_for_window(
                state.config.ais_weights,
                b.event_count,
                b.compliance_observed_count,
                b.sacrifice_observed_count,
            );
            let engine = scoring_core::AisEngine::new(weights)
                .map_err(|e| AppError::Internal(anyhow::anyhow!(e)))?;
            let inputs = scoring_core::AisComponentInputs {
                performance_variance: b.avg_variance,
                hgi_raw: b.avg_hgi,
                gpu_hours_verified: b.sum_gpu_hours,
                penalty_ratio: b.penalty_ratio,
                zk_verified_event_ratio: b.zk_verified_event_ratio,
            };
            let breakdown = engine.score_with_tier(&inputs, tier);
            Ok(AisHistoryPoint {
                bucket_start: b.bucket_start,
                ais: breakdown.ais,
                entropy: breakdown.s_entropy,
                grounding: breakdown.s_grounding,
                sacrifice: breakdown.s_sacrifice,
                compliance: compliance_view(bucket_observed, &breakdown).0,
                zk_boost: breakdown.zk_boost,
                event_count: b.event_count,
            })
        })
        .collect::<Result<Vec<_>, AppError>>()?;

    Ok(Json(points))
}

#[derive(Debug, Serialize, ToSchema)]
pub struct VolumeBucket {
    pub bucket_start: chrono::DateTime<Utc>,
    pub count: i64,
    pub flagged_count: i64,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/telemetry/volume",
    params(
        ("id" = String, Path, description = "Agent DID"),
        ("bucket" = Option<String>, Query, description = "One of: 5m, 15m, 1h, 6h, 1d, 1w (default 1h)"),
        ("since" = Option<String>, Query, description = "RFC3339 timestamp; default now - 7 days"),
    ),
    responses(
        (status = 200, description = "Signed telemetry ingest volume, bucketed", body = Vec<VolumeBucket>),
        (status = 400, description = "Unsupported bucket value"),
        (status = 404, description = "Agent not found"),
    ),
    tag = "telemetry",
)]
pub async fn get_telemetry_volume(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Query(query): Query<HistoryQuery>,
) -> Result<Json<Vec<VolumeBucket>>, AppError> {
    if db::get_agent(&state.pool, &id).await?.is_none() {
        return Err(AppError::AgentNotFound(id));
    }

    let bucket = parse_bucket_interval(query.bucket.as_deref())?;
    let since = query.since.unwrap_or_else(default_history_since);

    let rows = db::telemetry_volume_buckets(&state.pool, &id, bucket, since).await?;
    let buckets = rows
        .into_iter()
        .map(|(bucket_start, count, flagged_count)| VolumeBucket {
            bucket_start,
            count,
            flagged_count,
        })
        .collect();

    Ok(Json(buckets))
}

#[derive(Debug, Serialize, ToSchema)]
pub struct OtelVolumeBucket {
    pub bucket_start: chrono::DateTime<Utc>,
    pub span_count: i64,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/otel/volume",
    params(
        ("id" = String, Path, description = "Agent DID"),
        ("bucket" = Option<String>, Query, description = "One of: 5m, 15m, 1h, 6h, 1d, 1w (default 1h)"),
        ("since" = Option<String>, Query, description = "RFC3339 timestamp; default now - 7 days"),
    ),
    responses(
        (status = 200, description = "Real OTLP span volume, bucketed. Unauthenticated data source (see otlp.rs) — no 404 on an unknown agent_id, since one was never required to exist.", body = Vec<OtelVolumeBucket>),
    ),
    tag = "telemetry",
)]
pub async fn get_otel_volume(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Query(query): Query<HistoryQuery>,
) -> Result<Json<Vec<OtelVolumeBucket>>, AppError> {
    let bucket = parse_bucket_interval(query.bucket.as_deref())?;
    let since = query.since.unwrap_or_else(default_history_since);

    let rows = db::otel_volume_buckets(&state.pool, &id, bucket, since).await?;
    let buckets = rows
        .into_iter()
        .map(|(bucket_start, span_count)| OtelVolumeBucket {
            bucket_start,
            span_count,
        })
        .collect();

    Ok(Json(buckets))
}

#[derive(Debug, Serialize, ToSchema)]
pub struct RecentTraceDto {
    pub trace_id: String,
    pub name: String,
    pub start_time: String,
}

#[derive(Debug, Deserialize)]
pub struct LimitQuery {
    #[serde(default)]
    pub limit: Option<i64>,
}

#[utoipa::path(
    get,
    path = "/v1/agent/{id}/otel/traces",
    params(
        ("id" = String, Path, description = "Agent DID"),
        ("limit" = Option<i64>, Query, description = "Max traces to return (default 20)"),
    ),
    responses(
        (status = 200, description = "Recent trace_ids for this agent (one row per root span, most recent first) — the list-discovery endpoint `GET /v1/traces/{trace_id}` itself never provided.", body = Vec<RecentTraceDto>),
    ),
    tag = "telemetry",
)]
pub async fn get_recent_traces(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Query(query): Query<LimitQuery>,
) -> Result<Json<Vec<RecentTraceDto>>, AppError> {
    let limit = query.limit.unwrap_or(20).clamp(1, 200);
    let rows = db::get_recent_root_spans(&state.pool, &id, limit).await?;
    let dtos = rows
        .into_iter()
        .map(|r| RecentTraceDto {
            trace_id: r.trace_id,
            name: r.name,
            start_time: r.start_time.to_rfc3339(),
        })
        .collect();
    Ok(Json(dtos))
}

// ---------------------------------------------------------------------------------
// GET /v1/traces/{trace_id} — LangSmith-style nested run-tree view over the real
// OTLP spans in `otel_spans` (see `trace_tree.rs` for the tree-building logic).
// Top-level (not under /agent/{id}/) because a trace_id is a global identifier —
// matches real OTel/LangSmith semantics, not scoped to a single agent's routes.
// ---------------------------------------------------------------------------------

#[derive(Debug, Serialize, ToSchema)]
pub struct TraceTreeResponse {
    pub trace_id: String,
    pub span_count: usize,
    /// True if the deepest branch was cut off (see `trace_tree::MAX_TREE_DEPTH`) —
    /// an honest signal that this isn't the complete tree, never silently dropped.
    pub truncated: bool,
    pub roots: Vec<crate::trace_tree::SpanTreeNode>,
}

#[utoipa::path(
    get,
    path = "/v1/traces/{trace_id}",
    params(("trace_id" = String, Path, description = "OTLP trace ID (hex)")),
    responses(
        (status = 200, description = "Nested span tree for this trace", body = TraceTreeResponse),
        (status = 404, description = "No spans found for this trace_id — unauthenticated data source (see otlp.rs), so this just means nothing was ever ingested under that ID, not that access was denied"),
    ),
    tag = "telemetry",
)]
pub async fn get_trace_tree(
    State(state): State<AppState>,
    Path(trace_id): Path<String>,
) -> Result<Json<TraceTreeResponse>, AppError> {
    let spans = db::get_otel_spans_for_trace(&state.pool, &trace_id).await?;
    if spans.is_empty() {
        return Err(AppError::TraceNotFound(trace_id));
    }
    let span_count = spans.len();
    let result = crate::trace_tree::build_tree(spans);

    Ok(Json(TraceTreeResponse {
        trace_id,
        span_count,
        truncated: result.truncated,
        roots: result.roots,
    }))
}

// ---------------------------------------------------------------------------
// Verification Ladder: rung 2 (DNS/GitHub) and rung 3 (Nitro TEE)
// ---------------------------------------------------------------------------
// `SERVER_VERIFIED_TIER` above is the REGISTRATION floor and stays a constant —
// registration genuinely cannot establish more than tier 1. Rungs above it are
// evidence-backed and live in `identity_verifications` (migration 0011), so the
// tier an agent actually gets is the floor unioned with its active verifications.
// Because that union is computed from live rows with expiry applied in SQL, a
// lapsed domain lowers the tier on its own rather than needing a sweep job.

#[derive(Debug, serde::Deserialize, utoipa::ToSchema)]
pub struct DnsChallengeRequest {
    /// Domain the agent claims to control, e.g. "xibalbatechsol.com".
    pub domain: String,
}

#[derive(Debug, serde::Serialize, utoipa::ToSchema)]
pub struct DnsChallengeResponse {
    pub domain: String,
    pub nonce: String,
    /// The exact string to sign with the agent's Ed25519 key.
    pub message_to_sign: String,
    /// Where to publish, and what the value must look like once signed.
    pub txt_record_name: String,
    pub txt_record_value_format: String,
    pub expires_at: chrono::DateTime<chrono::Utc>,
}

/// Issue a DNS challenge. The nonce is generated SERVER-SIDE and stored; a client
/// cannot choose it, which is what stops a TXT record published once from
/// verifying forever.
pub async fn request_dns_challenge(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Json(req): Json<DnsChallengeRequest>,
) -> Result<Json<DnsChallengeResponse>, AppError> {
    use crate::verification as v;

    let domain = req.domain.trim().to_lowercase();
    v::validate_domain(&domain).map_err(|e| AppError::BadRequest(e.to_string()))?;

    let agent = db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    if agent.ed25519_pubkey.is_none() {
        return Err(AppError::BadRequest(
            "agent has no Ed25519 key registered; DNS verification signs with that key".to_string(),
        ));
    }

    let nonce = uuid::Uuid::new_v4().simple().to_string();
    let expires_at =
        db::issue_dns_challenge(&state.pool, &id, &domain, &nonce, v::CHALLENGE_TTL_MINUTES)
            .await?;

    Ok(Json(DnsChallengeResponse {
        message_to_sign: v::challenge_message(&id, &domain, &nonce),
        txt_record_name: format!("_integrity.{domain}"),
        txt_record_value_format: v::expected_txt_record("<hex-ed25519-signature>"),
        domain,
        nonce,
        expires_at,
    }))
}

#[derive(Debug, serde::Serialize, utoipa::ToSchema)]
pub struct VerificationResponse {
    pub agent_id: String,
    pub method: String,
    pub subject: String,
    pub tier_granted: i32,
    pub effective_tier: i32,
    pub expires_at: Option<chrono::DateTime<chrono::Utc>>,
}

/// Verify a previously-issued DNS challenge and grant tier 2 on success.
///
/// Every input to the verdict is server-held: the nonce came from our DB, the
/// public key came from registration, and the TXT record is resolved by us over
/// DoH from two independent resolvers that must agree. The request body only says
/// *which* domain to look at.
pub async fn verify_dns(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Json(req): Json<DnsChallengeRequest>,
) -> Result<Json<VerificationResponse>, AppError> {
    use crate::verification as v;

    let domain = req.domain.trim().to_lowercase();
    v::validate_domain(&domain).map_err(|e| AppError::BadRequest(e.to_string()))?;

    let agent = db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    let pubkey = agent
        .ed25519_pubkey
        .ok_or_else(|| AppError::BadRequest("agent has no Ed25519 key registered".to_string()))?;

    let nonce = db::get_active_dns_challenge(&state.pool, &id, &domain)
        .await?
        .ok_or_else(|| {
            AppError::BadRequest(
                "no active challenge for this domain — POST /verify/dns/challenge first \
                 (challenges expire, by design)"
                    .to_string(),
            )
        })?;

    // A dedicated client rather than a shared one on AppState: domain
    // verification is a rare, human-initiated operation (not a hot path), and the
    // timeouts it wants are stricter than a general-purpose client's — a DoH
    // lookup that hangs must fail the verification quickly rather than occupy a
    // request worker.
    let http = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(5))
        .user_agent("integrity-oracle/domain-verification")
        .build()
        .map_err(|e| AppError::Internal(anyhow::anyhow!("http client: {e}")))?;

    let records = v::resolve_verification_txt(&http, &domain)
        .await
        .map_err(|e| AppError::BadRequest(e.to_string()))?;

    let signature = v::verify_txt_records(&records, &pubkey, &id, &domain, &nonce)
        .map_err(|e| AppError::BadRequest(e.to_string()))?;

    let expires_at = chrono::Utc::now() + chrono::Duration::days(v::DNS_VERIFICATION_TTL_DAYS);
    let evidence = serde_json::to_value(v::dns_evidence(&domain, &signature, &nonce))
        .unwrap_or_else(|_| serde_json::json!({"domain": domain}));

    let row = db::record_identity_verification(
        &state.pool,
        &id,
        "dns_txt",
        v::TIER_DNS_VERIFIED,
        &domain,
        evidence,
        Some(expires_at),
    )
    .await?;

    // Consume only AFTER the verification is durably recorded. Consuming first
    // would burn the nonce on a DB failure and force the operator to re-publish
    // a new TXT record for a proof that actually succeeded.
    db::consume_dns_challenge(&state.pool, &id, &domain).await?;

    let effective =
        db::effective_verification_tier(&state.pool, &id, agent.verification_tier).await?;

    tracing::info!(agent_id = %id, %domain, effective_tier = effective, "DNS verification granted");

    Ok(Json(VerificationResponse {
        agent_id: id,
        method: row.method,
        subject: row.subject,
        tier_granted: row.tier_granted,
        effective_tier: effective,
        expires_at: row.expires_at,
    }))
}

#[derive(Debug, serde::Serialize, utoipa::ToSchema)]
pub struct VerificationListResponse {
    pub agent_id: String,
    pub registration_tier: i32,
    pub effective_tier: i32,
    /// `verified` = earned through registration + unexpired evidence.
    /// `dev_override` = ASSERTED by local configuration and not proven. Always
    /// present so a consumer never has to infer which kind of tier this is.
    pub tier_source: crate::verification::TierSource,
    /// AIS ceiling implied by `effective_tier` — surfaced because the ceiling
    /// silently binding is exactly how this whole subsystem's absence went
    /// unnoticed (raw AIS 704 reported as 600, ZK boost worth nothing).
    pub ais_ceiling: f64,
    pub verifications: Vec<db::IdentityVerificationRow>,
}

pub async fn get_verifications(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<VerificationListResponse>, AppError> {
    let agent = db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    let verifications = db::list_identity_verifications(&state.pool, &id).await?;
    let (effective, tier_source) =
        db::effective_tier_with_source(&state.pool, &id, agent.verification_tier).await?;

    Ok(Json(VerificationListResponse {
        agent_id: id,
        registration_tier: agent.verification_tier,
        effective_tier: effective,
        tier_source,
        ais_ceiling: scoring_core::AisEngine::ceiling_for_tier(effective),
        verifications,
    }))
}

#[derive(Debug, serde::Serialize, utoipa::ToSchema)]
pub struct VerificationRevocationChallengeResponse {
    pub agent_id: String,
    pub verification_id: i64,
    pub nonce: String,
    /// The reason is chosen when submitting the revocation and is encoded into
    /// the signed message. This template pins the cross-client wire format.
    pub message_format: String,
    pub expires_at: chrono::DateTime<chrono::Utc>,
}

#[derive(Debug, serde::Deserialize, utoipa::ToSchema)]
pub struct VerificationRevocationRequest {
    /// Hex Ed25519 signature by the key registered for this DID.
    pub signature: String,
    /// Human-readable audit reason. It is part of the signed message and is
    /// stored on the evidence row; raw credentials or PII do not belong here.
    #[serde(default = "default_revocation_reason")]
    pub reason: String,
}

fn default_revocation_reason() -> String {
    "agent-requested".to_string()
}

#[derive(Debug, serde::Serialize, utoipa::ToSchema)]
pub struct VerificationRevocationResponse {
    pub agent_id: String,
    pub verification_id: i64,
    pub revoked_at: chrono::DateTime<chrono::Utc>,
    pub revoked_reason: String,
    pub effective_tier: i32,
}

/// Issue a fresh nonce for revoking one evidence row. Issuing a challenge is
/// harmless without the agent's private key; the subsequent request is what
/// authorizes the state change.
pub async fn request_verification_revocation_challenge(
    State(state): State<AppState>,
    Path((id, verification_id)): Path<(String, i64)>,
) -> Result<Json<VerificationRevocationChallengeResponse>, AppError> {
    use crate::verification as v;

    let agent = db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    if agent.ed25519_pubkey.is_none() {
        return Err(AppError::BadRequest(
            "agent has no Ed25519 key registered; revocation requires its signature".to_string(),
        ));
    }
    db::get_revocable_identity_verification(&state.pool, &id, verification_id)
        .await?
        .ok_or_else(|| {
            AppError::BadRequest(
                "verification does not exist for this agent or is already revoked".to_string(),
            )
        })?;

    let subject = format!("revoke:{verification_id}");
    let nonce = uuid::Uuid::new_v4().simple().to_string();
    let expires_at =
        db::issue_dns_challenge(&state.pool, &id, &subject, &nonce, v::CHALLENGE_TTL_MINUTES)
            .await?;

    Ok(Json(VerificationRevocationChallengeResponse {
        agent_id: id,
        verification_id,
        nonce,
        message_format:
            "integrity-verification-revoke:v1:<did>:<verification_id>:<nonce>:<hex-utf8-reason>"
                .to_string(),
        expires_at,
    }))
}

/// Revoke one verification with a fresh, agent-signed challenge. The evidence
/// is retained, not deleted, and effective tier drops immediately because every
/// tier read filters `revoked_at IS NULL`.
pub async fn revoke_verification(
    State(state): State<AppState>,
    Path((id, verification_id)): Path<(String, i64)>,
    Json(req): Json<VerificationRevocationRequest>,
) -> Result<Json<VerificationRevocationResponse>, AppError> {
    use crate::verification as v;

    let reason = req.reason.trim();
    if reason.is_empty() || reason.len() > 500 {
        return Err(AppError::BadRequest(
            "revocation reason must contain 1-500 UTF-8 bytes".to_string(),
        ));
    }
    let agent = db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    let pubkey = agent
        .ed25519_pubkey
        .as_deref()
        .ok_or_else(|| AppError::BadRequest("agent has no Ed25519 key registered".to_string()))?;
    db::get_revocable_identity_verification(&state.pool, &id, verification_id)
        .await?
        .ok_or_else(|| {
            AppError::BadRequest(
                "verification does not exist for this agent or is already revoked".to_string(),
            )
        })?;

    let subject = format!("revoke:{verification_id}");
    let nonce = db::get_active_dns_challenge(&state.pool, &id, &subject)
        .await?
        .ok_or_else(|| {
            AppError::BadRequest("no active revocation challenge — request one first".to_string())
        })?;
    v::verify_revocation_signature(pubkey, &id, verification_id, &nonce, reason, &req.signature)
        .map_err(|_| AppError::Unauthorized)?;

    let row = db::revoke_identity_verification(&state.pool, &id, verification_id, reason, &subject)
        .await?
        .ok_or_else(|| {
            AppError::BadRequest(
                "verification was already revoked or its challenge expired".to_string(),
            )
        })?;
    let effective =
        db::effective_verification_tier(&state.pool, &id, agent.verification_tier).await?;

    tracing::info!(agent_id = %id, verification_id, effective_tier = effective, %reason,
                   "identity verification revoked by agent");
    let revoked_at = row.revoked_at.ok_or_else(|| {
        AppError::Internal(anyhow::anyhow!("revocation UPDATE returned no revoked_at"))
    })?;

    Ok(Json(VerificationRevocationResponse {
        agent_id: id,
        verification_id,
        revoked_at,
        revoked_reason: reason.to_string(),
        effective_tier: effective,
    }))
}

#[derive(Debug, serde::Deserialize, utoipa::ToSchema)]
pub struct GithubVerifyRequest {
    /// GitHub login the agent claims to control.
    pub login: String,
    /// Public repo holding `.well-known/integrity-verification.txt`.
    /// Defaults to `<login>.github.io`. Ownership is re-checked server-side, so
    /// naming a repo here cannot be used to claim someone else's namespace.
    #[serde(default)]
    pub repo: Option<String>,
}

/// Issue a challenge for GitHub-identity verification.
///
/// Same ladder rung as DNS (tier 2, "control of a namespace"), against a namespace
/// the agent can write to via API — which is what makes the climb automatable with
/// no operator editing a zone file by hand.
pub async fn request_github_challenge(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Json(req): Json<GithubVerifyRequest>,
) -> Result<Json<DnsChallengeResponse>, AppError> {
    use crate::verification as v;

    let login = req.login.trim().to_lowercase();
    v::validate_github_login(&login).map_err(|e| AppError::BadRequest(e.to_string()))?;

    let agent = db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    if agent.ed25519_pubkey.is_none() {
        return Err(AppError::BadRequest(
            "agent has no Ed25519 key registered".to_string(),
        ));
    }

    let subject = v::github_subject(&login);
    let nonce = uuid::Uuid::new_v4().simple().to_string();
    // Challenges are keyed by (agent, subject); `github:<login>` cannot collide
    // with a domain, so the same table serves both methods.
    let expires_at =
        db::issue_dns_challenge(&state.pool, &id, &subject, &nonce, v::CHALLENGE_TTL_MINUTES)
            .await?;

    Ok(Json(DnsChallengeResponse {
        message_to_sign: v::challenge_message(&id, &subject, &nonce),
        txt_record_name: format!("public gist file `{}`", v::GITHUB_MARKER_FILENAME),
        txt_record_value_format: v::expected_txt_record("<hex-ed25519-signature>"),
        domain: subject,
        nonce,
        expires_at,
    }))
}

/// Verify control of a GitHub identity and grant tier 2.
pub async fn verify_github(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Json(req): Json<GithubVerifyRequest>,
) -> Result<Json<VerificationResponse>, AppError> {
    use crate::verification as v;

    let login = req.login.trim().to_lowercase();
    v::validate_github_login(&login).map_err(|e| AppError::BadRequest(e.to_string()))?;
    let subject = v::github_subject(&login);

    let agent = db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    let pubkey = agent
        .ed25519_pubkey
        .ok_or_else(|| AppError::BadRequest("agent has no Ed25519 key registered".to_string()))?;

    let nonce = db::get_active_dns_challenge(&state.pool, &id, &subject)
        .await?
        .ok_or_else(|| {
            AppError::BadRequest(
                "no active challenge for this identity — request one first".to_string(),
            )
        })?;

    let http = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(10))
        .user_agent("integrity-oracle/identity-verification")
        .build()
        .map_err(|e| AppError::Internal(anyhow::anyhow!("http client: {e}")))?;

    // Try the repo file first, then gists. Repo-file publication is what a
    // fine-grained PAT can actually do -- gist creation needs a scope such tokens
    // frequently cannot grant (`403 Resource not accessible by personal access
    // token`). Both are equally strong proofs; the fallback exists so an agent
    // whose token *can* write gists is not forced to create a repo.
    let repo = req
        .repo
        .clone()
        .unwrap_or_else(|| format!("{login}.github.io"));
    let mut payloads: Vec<String> = Vec::new();
    let mut attempts: Vec<String> = Vec::new();

    match v::fetch_github_repo_payload(&http, &login, &repo).await {
        Ok(p) => payloads.push(p),
        Err(e) => attempts.push(format!("repo {login}/{repo}: {e}")),
    }
    if payloads.is_empty() {
        match v::fetch_github_challenge_payloads(&http, &login).await {
            Ok(mut p) => payloads.append(&mut p),
            Err(e) => attempts.push(format!("gists: {e}")),
        }
    }
    if payloads.is_empty() {
        return Err(AppError::BadRequest(format!(
            "no signed challenge found -- {}",
            attempts.join("; ")
        )));
    }

    let signature = v::verify_github_payloads(&payloads, &pubkey, &id, &subject, &nonce)
        .map_err(|e| AppError::BadRequest(e.to_string()))?;

    // GitHub verifications expire like DNS ones: account control is a claim about
    // the present, and accounts get transferred, renamed or compromised.
    let expires_at = chrono::Utc::now() + chrono::Duration::days(v::DNS_VERIFICATION_TTL_DAYS);
    let evidence = serde_json::json!({
        "method": "github_gist",
        "login": login,
        "signature": signature,
        "nonce": nonce,
        "marker_file": v::GITHUB_MARKER_FILENAME,
        "challenge_format": "integrity-domain-verification:v1:<did>:<subject>:<nonce>",
    });

    let row = db::record_identity_verification(
        &state.pool,
        &id,
        // Same rung and same proof shape as DNS, but recorded under its own method
        // name: an audit row claiming `dns_txt` for a proof read from GitHub's API
        // misdescribes how it was obtained (see migration 0012).
        "github",
        v::TIER_DNS_VERIFIED,
        &subject,
        evidence,
        Some(expires_at),
    )
    .await?;

    db::consume_dns_challenge(&state.pool, &id, &subject).await?;

    let effective =
        db::effective_verification_tier(&state.pool, &id, agent.verification_tier).await?;

    tracing::info!(agent_id = %id, %login, effective_tier = effective, "GitHub verification granted");

    Ok(Json(VerificationResponse {
        agent_id: id,
        method: row.method,
        subject: row.subject,
        tier_granted: row.tier_granted,
        effective_tier: effective,
        expires_at: row.expires_at,
    }))
}

// ---------------------------------------------------------------------------
// Verification Ladder rung 3: remote TEE attestation
// ---------------------------------------------------------------------------

#[derive(Debug, serde::Deserialize, utoipa::ToSchema)]
pub struct TeeVerifyRequest {
    /// Base64-encoded raw CBOR attestation document, exactly as the Nitro
    /// Security Module produced it. Not re-encoded or wrapped — the signature
    /// covers specific bytes and any re-serialization risks changing them.
    pub attestation_document_b64: String,
}

/// Issue a challenge nonce for TEE attestation.
///
/// The nonce is what binds an attestation to *this agent, now*. Nitro's NSM
/// embeds a caller-supplied nonce in the signed document, so an attestation
/// generated for someone else — or captured and replayed later — carries the
/// wrong nonce and is refused. Without it, any valid Nitro document from any
/// enclave anywhere would grant tier 3.
pub async fn request_tee_challenge(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<DnsChallengeResponse>, AppError> {
    use crate::verification as v;

    db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;

    let subject = "tee:nitro".to_string();
    let nonce = uuid::Uuid::new_v4().simple().to_string();
    let expires_at =
        db::issue_dns_challenge(&state.pool, &id, &subject, &nonce, v::CHALLENGE_TTL_MINUTES)
            .await?;

    Ok(Json(DnsChallengeResponse {
        message_to_sign: format!(
            "supply this nonce to the NSM when generating the attestation document: {nonce}"
        ),
        txt_record_name: "AWS Nitro NSM GetAttestationDoc(nonce=...)".to_string(),
        txt_record_value_format: "base64(raw CBOR attestation document)".to_string(),
        domain: subject,
        nonce,
        expires_at,
    }))
}

/// Verify a Nitro attestation document and grant tier 3.
///
/// Fails closed at every step. There is no path here that grants a tier without
/// a cryptographically valid document chaining to AWS's pinned root — generating
/// such a document requires real enclave hardware, which is the entire point of
/// the rung.
pub async fn verify_tee(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Json(req): Json<TeeVerifyRequest>,
) -> Result<Json<VerificationResponse>, AppError> {
    use base64::Engine;

    use crate::attestation as att;
    use crate::verification as v;

    let agent = db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;

    let subject = "tee:nitro".to_string();
    let nonce = db::get_active_dns_challenge(&state.pool, &id, &subject)
        .await?
        .ok_or_else(|| {
            AppError::BadRequest(
                "no active TEE challenge — request one first (challenges expire)".to_string(),
            )
        })?;

    let document = base64::engine::general_purpose::STANDARD
        .decode(req.attestation_document_b64.trim())
        .map_err(|e| {
            AppError::BadRequest(format!("attestation_document_b64 is not base64: {e}"))
        })?;

    // Vendored into this crate on purpose -- see backend/trust_roots/README.md:
    // the Docker build context is ./integrity-oracle, and a trust anchor should be
    // owned by the service that pins it, not reached for across packages.
    let root_pem = include_str!("../trust_roots/aws_nitro_root_g1.pem");
    let outcome = att::verify_nitro_attestation(&document, root_pem, true)
        .map_err(|e| AppError::BadRequest(format!("attestation document rejected: {e}")))?;

    if !outcome.valid {
        return Err(AppError::BadRequest(format!(
            "attestation did not verify: {}",
            outcome.errors.join("; ")
        )));
    }

    // Bind the document to THIS challenge. A valid attestation from an unrelated
    // enclave proves that enclave exists; it says nothing about this agent.
    let doc_nonce = outcome
        .nonce
        .as_ref()
        .map(|n| String::from_utf8_lossy(n).to_string())
        .unwrap_or_default();
    if doc_nonce.trim() != nonce {
        return Err(AppError::BadRequest(
            "attestation document does not carry this challenge's nonce — \
             generate a fresh document with the issued nonce"
                .to_string(),
        ));
    }

    // TEE attestations expire fast relative to namespace proofs: an enclave
    // measurement is a statement about a running instance, and instances are
    // replaced. 30 days, versus 90 for a domain.
    let expires_at = chrono::Utc::now() + chrono::Duration::days(30);
    let evidence = serde_json::json!({
        "method": "tee_nitro",
        "module_id": outcome.module_id,
        "pcrs": outcome.pcrs,
        "timestamp_ms": outcome.timestamp_ms,
        "root_pinned_sha256": att::AWS_NITRO_ROOT_SHA256,
        "nonce": nonce,
    });

    let row = db::record_identity_verification(
        &state.pool,
        &id,
        "tee_nitro",
        v::TIER_KYC_VERIFIED, // rung 3
        &subject,
        evidence,
        Some(expires_at),
    )
    .await?;

    db::consume_dns_challenge(&state.pool, &id, &subject).await?;

    let effective =
        db::effective_verification_tier(&state.pool, &id, agent.verification_tier).await?;

    tracing::info!(agent_id = %id, module_id = ?outcome.module_id, effective_tier = effective,
                   "TEE attestation verified");

    Ok(Json(VerificationResponse {
        agent_id: id,
        method: row.method,
        subject: row.subject,
        tier_granted: row.tier_granted,
        effective_tier: effective,
        expires_at: row.expires_at,
    }))
}

// ---------------------------------------------------------------------------
// Verification Ladder rung 3: provider-neutral signed KYC receipts
// ---------------------------------------------------------------------------

#[derive(Debug, serde::Deserialize, utoipa::ToSchema)]
pub struct KycChallengeRequest {
    /// Lowercase provider id configured in `KYC_PROVIDER_KEYS`.
    pub provider: String,
}

#[derive(Debug, serde::Serialize, utoipa::ToSchema)]
pub struct KycChallengeResponse {
    pub agent_id: String,
    pub provider: String,
    pub nonce: String,
    pub assurance_profile: String,
    pub message_format: String,
    pub expires_at: chrono::DateTime<chrono::Utc>,
}

/// Issue a nonce for a trusted KYC verifier. The verifier may be a self-hosted
/// open-source deployment; authority comes from its operator-configured signing key,
/// not from a client claiming that checks ran.
#[utoipa::path(
    post,
    path = "/v1/agent/{id}/verify/kyc/challenge",
    request_body = KycChallengeRequest,
    responses(
        (status = 200, description = "KYC receipt challenge issued", body = KycChallengeResponse),
        (status = 400, description = "Provider is not trusted"),
        (status = 404, description = "Agent not found"),
    ),
    tag = "verification",
)]
pub async fn request_kyc_challenge(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Json(req): Json<KycChallengeRequest>,
) -> Result<Json<KycChallengeResponse>, AppError> {
    use crate::verification as v;

    db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;

    let provider = req.provider.trim().to_ascii_lowercase();
    if !state.config.kyc_provider_keys.contains_key(&provider) {
        return Err(AppError::BadRequest(
            "KYC provider is not configured as a trusted receipt issuer".to_string(),
        ));
    }

    let subject = format!("kyc:{provider}");
    let nonce = uuid::Uuid::new_v4().simple().to_string();
    let expires_at =
        db::issue_dns_challenge(&state.pool, &id, &subject, &nonce, v::CHALLENGE_TTL_MINUTES)
            .await?;

    Ok(Json(KycChallengeResponse {
        agent_id: id,
        provider,
        nonce,
        assurance_profile: crate::kyc::OPEN_SOURCE_ASSURANCE_PROFILE.to_string(),
        message_format: "integrity-kyc-receipt:v1:<agent_did>:<provider>:<opaque_subject_reference>:<assurance_profile>:<document_authenticity_0_or_1>:<biometric_liveness_0_or_1>:<sanctions_pep_screening_0_or_1>:<verified_at_unix>:<expires_at_unix>:<nonce>".to_string(),
        expires_at,
    }))
}

/// Verify and persist a minimal KYC receipt. No raw identity attributes enter this
/// handler: the provider-local opaque reference is the only subject identifier stored.
#[utoipa::path(
    post,
    path = "/v1/agent/{id}/verify/kyc",
    request_body = crate::kyc::KycReceipt,
    responses(
        (status = 200, description = "Trusted KYC receipt verified", body = VerificationResponse),
        (status = 400, description = "Receipt rejected"),
        (status = 404, description = "Agent not found"),
    ),
    tag = "verification",
)]
pub async fn verify_kyc_receipt(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Json(mut receipt): Json<crate::kyc::KycReceipt>,
) -> Result<Json<VerificationResponse>, AppError> {
    use crate::verification as v;

    let agent = db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    receipt.provider = receipt.provider.trim().to_ascii_lowercase();
    let provider_key = state
        .config
        .kyc_provider_keys
        .get(&receipt.provider)
        .ok_or_else(|| {
            AppError::BadRequest(
                "KYC provider is not configured as a trusted receipt issuer".to_string(),
            )
        })?;
    let challenge_subject = format!("kyc:{}", receipt.provider);
    let nonce = db::get_active_dns_challenge(&state.pool, &id, &challenge_subject)
        .await?
        .ok_or_else(|| {
            AppError::BadRequest(
                "no active KYC challenge for this provider — request one first".to_string(),
            )
        })?;

    let receipt_hash =
        crate::kyc::verify_receipt(&receipt, &id, &nonce, provider_key, chrono::Utc::now())
            .map_err(|e| AppError::BadRequest(e.to_string()))?;

    let evidence = serde_json::json!({
        "provider": &receipt.provider,
        "assurance_profile": &receipt.assurance_profile,
        "checks": &receipt.checks,
        "provider_verified_at": receipt.verified_at,
        "receipt_sha256": receipt_hash,
    });
    let row = db::record_identity_verification(
        &state.pool,
        &id,
        "kyc",
        v::TIER_KYC_VERIFIED,
        &receipt.opaque_subject_reference,
        evidence,
        Some(receipt.expires_at),
    )
    .await?;
    db::consume_dns_challenge(&state.pool, &id, &challenge_subject).await?;

    let effective =
        db::effective_verification_tier(&state.pool, &id, agent.verification_tier).await?;
    tracing::info!(agent_id = %id, provider = %receipt.provider,
                   receipt_sha256 = %receipt_hash, effective_tier = effective,
                   "trusted KYC receipt verified");

    Ok(Json(VerificationResponse {
        agent_id: id,
        method: row.method,
        subject: row.subject,
        tier_granted: row.tier_granted,
        effective_tier: effective,
        expires_at: row.expires_at,
    }))
}

// ---------------------------------------------------------------------------------
// ERC-8004 identity binding
//
// ERC-8004 is a public *discovery* projection of an Integrity agent, never a second
// identity or reputation authority (spec/integrity-protocol-v3.2.md §3.1: "must not
// maintain two reputation systems"). Linking is agent-initiated and fail-closed: a
// binding is recorded `verified` only after this handler independently reads the
// claimed token's owner/URI/wallet on chain AND fetches+validates the registration
// file's DID backlink (`erc8004::validate_registration`) — a one-way claim (registry
// says "agentId 7", but the registration file doesn't name this agent's DID back) is
// rejected outright, never stored as a soft "pending" state.
// ---------------------------------------------------------------------------------

const ERC8004_MAX_REGISTRATION_BYTES: usize = 64 * 1024;

#[derive(Debug, Deserialize, ToSchema)]
pub struct LinkErc8004Request {
    pub chain_id: i64,
    pub identity_registry_address: String,
    pub agent_token_id: String,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct Erc8004BindingResponse {
    pub agent_id: String,
    pub chain_id: i64,
    pub identity_registry_address: String,
    pub agent_token_id: String,
    pub registration_uri: String,
    pub registration_sha256: String,
    pub nft_owner_address: String,
    pub agent_wallet_address: Option<String>,
    pub sovereign_actor_address: Option<String>,
    pub wallet_confined: bool,
    pub binding_status: String,
    pub name: String,
    pub description: String,
    pub x402_support: bool,
    pub mcp_endpoint: Option<String>,
    pub a2a_endpoint: Option<String>,
    pub a2a_version: Option<String>,
    pub verified_at: chrono::DateTime<Utc>,
}

/// Fetches the content an `agentURI` resolves to. Only `https://` and `data:` URIs are
/// supported today — an `ipfs://` scheme is rejected with a clear error rather than
/// silently treated as unreachable, since wiring an IPFS gateway means picking one to
/// trust and that address isn't invented here (see `PRODUCTION_GAPS.md`). Size-capped at
/// `ERC8004_MAX_REGISTRATION_BYTES` regardless of scheme: a registration file is
/// metadata, not a payload, and an oversized response is treated as a protocol violation
/// rather than read to completion.
async fn fetch_registration_bytes(uri: &str) -> Result<Vec<u8>, AppError> {
    if let Some(data) = uri.strip_prefix("data:") {
        if !data.contains(";base64,") {
            return Err(AppError::BadRequest(
                "only base64-encoded data: URIs are supported for agentURI".to_string(),
            ));
        }
        let (_meta, encoded) = data
            .split_once(",")
            .ok_or_else(|| AppError::BadRequest("malformed data: URI in agentURI".to_string()))?;
        let bytes = base64::Engine::decode(&base64::engine::general_purpose::STANDARD, encoded)
            .map_err(|e| {
                AppError::BadRequest(format!("agentURI data: URI is not valid base64: {e}"))
            })?;
        if bytes.len() > ERC8004_MAX_REGISTRATION_BYTES {
            return Err(AppError::BadRequest(
                "agentURI data: URI exceeds size limit".to_string(),
            ));
        }
        return Ok(bytes);
    }
    if !uri.starts_with("https://") {
        return Err(AppError::BadRequest(
            "unsupported agentURI scheme — only https:// and data: URIs are supported \
             (ipfs:// gateway integration is a documented gap, not silently faked)"
                .to_string(),
        ));
    }
    let http = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(5))
        .user_agent("integrity-oracle/erc8004-verification")
        .build()
        .map_err(|e| AppError::Internal(anyhow::anyhow!("http client: {e}")))?;
    let resp = http
        .get(uri)
        .send()
        .await
        .map_err(|e| AppError::BadRequest(format!("failed to fetch agentURI: {e}")))?;
    if !resp.status().is_success() {
        return Err(AppError::BadRequest(format!(
            "agentURI returned HTTP {}",
            resp.status()
        )));
    }
    if resp
        .content_length()
        .is_some_and(|len| len as usize > ERC8004_MAX_REGISTRATION_BYTES)
    {
        return Err(AppError::BadRequest(
            "agentURI response exceeds size limit".to_string(),
        ));
    }
    let bytes = resp
        .bytes()
        .await
        .map_err(|e| AppError::BadRequest(format!("failed to read agentURI response: {e}")))?;
    if bytes.len() > ERC8004_MAX_REGISTRATION_BYTES {
        return Err(AppError::BadRequest(
            "agentURI response exceeds size limit".to_string(),
        ));
    }
    Ok(bytes.to_vec())
}

pub async fn link_erc8004_identity(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Json(req): Json<LinkErc8004Request>,
) -> Result<Json<Erc8004BindingResponse>, AppError> {
    db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;

    let current_chain_id = state.chain.chain_id() as i64;
    if req.chain_id != current_chain_id {
        return Err(AppError::BadRequest(format!(
            "cross-chain ERC-8004 binding not yet supported — this oracle is configured \
             for chain {current_chain_id}, request named chain {}",
            req.chain_id
        )));
    }
    let registry = Address::from_str(&req.identity_registry_address).map_err(|_| {
        AppError::BadRequest("identity_registry_address is not a valid address".to_string())
    })?;
    let token_id = U256::from_str(&req.agent_token_id)
        .map_err(|_| AppError::BadRequest("agent_token_id is not a valid uint256".to_string()))?;

    let onchain = state
        .chain
        .read_erc8004_identity(registry, token_id)
        .await?;

    let bytes = fetch_registration_bytes(&onchain.uri).await?;
    let sha256 = {
        use sha2::{Digest, Sha256};
        hex::encode(Sha256::digest(&bytes))
    };
    let expected_registry =
        crate::erc8004::caip10(current_chain_id as u64, &req.identity_registry_address);
    let verified =
        crate::erc8004::validate_registration(&bytes, &id, &expected_registry, &req.agent_token_id)
            .map_err(AppError::BadRequest)?;

    let owner_str = format!("{:#x}", onchain.owner);
    let wallet_str = onchain.wallet.map(|w| format!("{w:#x}"));

    let onchain_record = db::get_agent_onchain_record(&state.pool, &id, current_chain_id).await?;
    let sovereign_actor = onchain_record
        .as_ref()
        .filter(|rec| rec.retired_at.is_none())
        .and_then(|rec| rec.actor.clone());
    let wallet_confined = match (&wallet_str, &sovereign_actor) {
        (Some(w), Some(actor)) => w.eq_ignore_ascii_case(actor),
        _ => false,
    };

    db::upsert_erc8004_binding(
        &state.pool,
        &id,
        current_chain_id,
        &req.identity_registry_address,
        &req.agent_token_id,
        &onchain.uri,
        &sha256,
        &owner_str,
        wallet_str.as_deref(),
        "verified",
    )
    .await?;

    tracing::info!(
        agent_id = %id,
        chain_id = current_chain_id,
        agent_token_id = %req.agent_token_id,
        wallet_confined = wallet_confined,
        "ERC-8004 identity binding verified and recorded"
    );

    Ok(Json(Erc8004BindingResponse {
        agent_id: id,
        chain_id: current_chain_id,
        identity_registry_address: req.identity_registry_address,
        agent_token_id: req.agent_token_id,
        registration_uri: onchain.uri,
        registration_sha256: sha256,
        nft_owner_address: owner_str,
        agent_wallet_address: wallet_str,
        sovereign_actor_address: sovereign_actor,
        wallet_confined,
        binding_status: "verified".to_string(),
        name: verified.name,
        description: verified.description,
        x402_support: verified.x402_support,
        mcp_endpoint: verified.mcp_endpoint,
        a2a_endpoint: verified.a2a_endpoint,
        a2a_version: verified.a2a_version,
        verified_at: Utc::now(),
    }))
}

pub async fn get_erc8004_identity(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<Option<db::Erc8004BindingRow>>, AppError> {
    db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    Ok(Json(db::get_erc8004_binding(&state.pool, &id).await?))
}

// ---------------------------------------------------------------------------------
// Intent/outcome reconciliation — see `db::reconcile_agent_intent_outcome`'s doc
// comment for the mechanism and its known same-shaped-call collision limitation.
// ---------------------------------------------------------------------------------

pub async fn get_intent_outcome_reconciliation(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<Vec<db::IntentOutcomeRow>>, AppError> {
    db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    Ok(Json(
        db::reconcile_agent_intent_outcome(&state.pool, &id, 200).await?,
    ))
}

/// Anchoring coverage for an agent: of the actions it actually executed, what fraction
/// carried a prior signed intent. Aggregates the last 500 reconciliation rows. See
/// `db::agent_anchoring_coverage`. Findings (unanchored/conflicted executions) are capped at 50.
pub async fn get_agent_anchoring_coverage(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<db::AnchoringCoverage>, AppError> {
    db::get_agent(&state.pool, &id)
        .await?
        .ok_or_else(|| AppError::AgentNotFound(id.clone()))?;
    Ok(Json(
        db::agent_anchoring_coverage(&state.pool, &id, 500, 50).await?,
    ))
}

#[cfg(test)]
mod telemetry_version_tests {
    use super::*;

    fn request(schema_version: Option<i64>, observed_at: Option<DateTime<Utc>>) -> TelemetryIngestRequest {
        TelemetryIngestRequest {
            schema_version,
            evidence_tier: "signed_agent".to_string(),
            agent_id: "did:integrity:test".to_string(),
            nonce: 1,
            observed_at,
            otel_spans: Vec::new(),
            derived_signals: DerivedSignals {
                entropy: 0.0,
                grounding: 0.0,
                sacrifice: 0.0,
                compliance: 0.0,
                billed_cost: None,
            },
            zk_proof: None,
            signature: "0x".to_string(),
            judge_evaluation: None,
        }
    }

    #[test]
    fn historical_envelopes_may_omit_observation_time() {
        assert!(validate_telemetry_schema_version(&request(None, None)).is_ok());
        assert!(validate_telemetry_schema_version(&request(Some(1), None)).is_ok());
    }

    #[test]
    fn current_envelopes_require_signed_observation_time() {
        let missing = validate_telemetry_schema_version(&request(Some(2), None));
        assert!(matches!(missing, Err(AppError::BadRequest(message)) if message.contains("observed_at")));
        assert!(validate_telemetry_schema_version(&request(Some(2), Some(Utc::now()))).is_ok());
        assert!(validate_telemetry_schema_version(&request(Some(3), Some(Utc::now()))).is_ok());
    }

    #[test]
    fn unknown_envelope_versions_fail_closed() {
        let result = validate_telemetry_schema_version(&request(Some(99), Some(Utc::now())));
        assert!(matches!(result, Err(AppError::BadRequest(message)) if message.contains("unsupported")));
    }
}

#[cfg(test)]
mod ais_weights_for_window_tests {
    use super::*;
    use scoring_core::AisWeights;

    #[test]
    fn window_with_no_observed_compliance_uses_renormalized_weights() {
        let axes = ais_weights_for_window(AisWeights::default(), 10, 0, 10);
        assert!(!axes.compliance_observed);
        assert!(axes.sacrifice_observed);
        assert_eq!(axes.weights, AisWeights::default().without_compliance().unwrap());
    }

    #[test]
    fn window_with_every_axis_observed_keeps_configured_weights() {
        let axes = ais_weights_for_window(AisWeights::default(), 10, 1, 1);
        assert!(axes.compliance_observed && axes.sacrifice_observed);
        assert_eq!(axes.weights, AisWeights::default());
    }

    #[test]
    fn window_with_no_attested_sacrifice_drops_the_sacrifice_weight() {
        // Every off-chain agent today: signed events, no compliance evidence, no attested
        // compute. Configured weights scored them exactly 0.0 through the zero sacrifice axis.
        let axes = ais_weights_for_window(AisWeights::default(), 132, 0, 0);
        assert!(!axes.compliance_observed && !axes.sacrifice_observed);
        assert_eq!(axes.weights, AisWeights::default().renormalized(false, false).unwrap());
        assert_eq!(axes.weights.w_sacrifice, 0.0);
    }

    #[test]
    fn empty_window_keeps_configured_weights() {
        let axes = ais_weights_for_window(AisWeights::default(), 0, 0, 0);
        assert_eq!(axes.weights, AisWeights::default());
        assert!(axes.compliance_observed && axes.sacrifice_observed);
    }

    #[test]
    fn unrenormalizable_profile_fails_closed_to_configured_weights() {
        let only_proxies = AisWeights { w_entropy: 0.0, w_grounding: 0.0, w_sacrifice: 0.5, w_compliance: 0.5 };
        let axes = ais_weights_for_window(only_proxies, 10, 0, 0);
        assert_eq!(axes.weights, only_proxies);
        assert!(axes.compliance_observed && axes.sacrifice_observed);
    }
}

#[cfg(test)]
mod unobserved_compliance_response_tests {
    use super::*;
    use scoring_core::{AisComponentInputs, AisEngine, AisWeights};

    fn breakdown(entropy_ok: bool, penalty_ratio: f64) -> scoring_core::AisBreakdown {
        let engine = AisEngine::new(AisWeights::default()).unwrap();
        // Low variance + high grounding pass their floors; the opposite fails them.
        let inputs = AisComponentInputs {
            performance_variance: if entropy_ok { 0.0 } else { 1.0e6 },
            hgi_raw: 0.9,
            gpu_hours_verified: 1.0,
            penalty_ratio,
            zk_verified_event_ratio: 0.0,
        };
        engine.score(&inputs)
    }

    #[test]
    fn unobserved_window_reports_null_compliance_and_gates_on_other_axes() {
        let good = breakdown(true, 0.0);
        assert!(good.gate_entropy_pass && good.gate_grounding_pass);
        let (c, gate) = compliance_view(false, &good);
        assert_eq!(c, None);
        assert_eq!(gate.compliance_pass, None);
        assert!(gate.would_pass, "observed axes pass -> gate passes");

        let bad = breakdown(false, 0.0);
        assert!(!bad.gate_entropy_pass);
        let (_, gate) = compliance_view(false, &bad);
        assert!(!gate.would_pass, "a failing observed axis still fails the gate");
        // Compliance cannot rescue it either way: the fabricated 1000 is not consulted.
        assert_eq!(gate.compliance_pass, None);
    }

    #[test]
    fn observed_window_is_unchanged() {
        let violating = breakdown(true, 1.0);
        let (c, gate) = compliance_view(true, &violating);
        assert_eq!(c, Some(violating.s_compliance));
        assert_eq!(gate.compliance_pass, Some(violating.gate_compliance_pass));
        assert_eq!(gate.would_pass, violating.gate_would_pass);
        assert!(!gate.would_pass, "observed full violation fails the gate");
        let clean = breakdown(true, 0.0);
        let (c, gate) = compliance_view(true, &clean);
        assert_eq!(c, Some(clean.s_compliance));
        assert_eq!(gate.compliance_pass, Some(true));
    }

    #[test]
    fn only_healthcare_vertical_has_a_compliance_check() {
        assert!(!vertical_has_no_compliance_check(1));
        for v in [0u8, 2, 3, 255] {
            assert!(vertical_has_no_compliance_check(v), "vertical {v} must be unobserved");
        }
    }
}

#[cfg(test)]
mod offchain_registration_handler_tests {
    use super::*;
    use crate::offchain_registration::{signing_message, DID_PREFIX};
    use crate::ratelimit::RateLimiter;
    use axum::response::IntoResponse;
    use ed25519_dalek::{Signer, SigningKey};

    const NOW: i64 = 1_800_000_000;

    fn request(timestamp: i64) -> OffchainRegisterRequest {
        let sk = SigningKey::from_bytes(&[7u8; 32]);
        let pk = hex::encode(sk.verifying_key().to_bytes());
        let did = format!("{DID_PREFIX}{}", hex::encode(Sha256::digest(sk.verifying_key().to_bytes())));
        let sig = hex::encode(sk.sign(&signing_message(&did, &pk, timestamp)).to_bytes());
        OffchainRegisterRequest {
            did: did.clone(),
            ed25519_pubkey_hex: pk,
            pubkey_multibase: None,
            timestamp,
            signature: sig,
            did_document: Some(serde_json::json!({
                "id": did,
                "controller": did,
                "verificationMethod": [{
                    "id": format!("{did}#key-1"),
                    "type": "Ed25519VerificationKey2020",
                    "publicKeyMultibase": "z6MkTest",
                }],
            })),
            handle: None,
        }
    }

    fn gate<'a>(limit: u32) -> RegistrationGate<'a> {
        RegistrationGate {
            require_identity_doc: true,
            invite_token_sha256: None,
            global_limit_per_minute: limit,
            per_ip_limit_per_minute: limit,
        }
    }

    async fn run(req: &OffchainRegisterRequest, limit: u32) -> Result<Vec<u8>, AppError> {
        precheck_offchain_registration(&RateLimiter::local_only(), &gate(limit), req, None, "203.0.113.7", NOW).await
    }

    fn status(e: AppError) -> u16 {
        e.into_response().status().as_u16()
    }

    #[tokio::test]
    async fn offchain_register_accepts_a_valid_proof() {
        let req = request(NOW);
        assert_eq!(run(&req, 30).await.unwrap(), hex::decode(&req.ed25519_pubkey_hex).unwrap());
    }

    #[tokio::test]
    async fn offchain_register_rejects_stale_timestamp_with_401() {
        let err = run(&request(NOW - 301), 30).await.unwrap_err();
        assert!(matches!(&err, AppError::ProofRejected(m) if m.contains("window")), "{err:?}");
        assert_eq!(status(err), 401);
    }

    #[tokio::test]
    async fn offchain_register_rejects_bad_signature_with_401() {
        let mut req = request(NOW);
        req.signature = "00".repeat(64);
        assert_eq!(status(run(&req, 30).await.unwrap_err()), 401);
    }

    #[tokio::test]
    async fn offchain_register_rejects_malformed_did_with_400() {
        let mut req = request(NOW);
        req.did = "did:web:example.com".to_string();
        // Keep the identity anchor matching so the request reaches proof checks.
        req.did_document = Some(serde_json::json!({
            "id": req.did,
            "verificationMethod": [{"id": "did:web:example.com#key-1", "type": "Ed25519VerificationKey2020"}],
        }));
        assert_eq!(status(run(&req, 30).await.unwrap_err()), 400);
    }

    #[tokio::test]
    async fn offchain_register_rejects_invalid_handle_with_400() {
        let mut req = request(NOW);
        req.handle = Some("Not A Handle".to_string());
        assert_eq!(status(run(&req, 30).await.unwrap_err()), 400);
    }

    #[tokio::test]
    async fn offchain_register_rate_limit_returns_429_before_verifying() {
        let limiter = RateLimiter::local_only();
        let mut req = request(NOW);
        req.signature = "00".repeat(64); // would be 401 if verified
        let first = precheck_offchain_registration(&limiter, &gate(1), &req, None, "203.0.113.7", NOW).await.unwrap_err();
        assert_eq!(status(first), 401);
        let second = precheck_offchain_registration(&limiter, &gate(1), &req, None, "203.0.113.7", NOW).await.unwrap_err();
        assert_eq!(status(second), 429, "the flood is rejected before any signature work");
    }

    #[tokio::test]
    async fn bare_registration_is_forbidden_by_default() {
        let mut req = request(NOW);
        req.did_document = None;
        let err = run(&req, 30).await.unwrap_err();
        assert!(matches!(&err, AppError::RegistrationForbidden(_)), "{err:?}");
        assert_eq!(status(err), 403);
    }

    #[tokio::test]
    async fn did_document_with_wrong_id_or_no_verification_method_is_forbidden() {
        let mut wrong_id = request(NOW);
        wrong_id.did_document = Some(serde_json::json!({
            "id": "did:integrity:0000000000000000000000000000000000000000000000000000000000000000",
            "verificationMethod": [{"id": "x#key-1", "type": "Ed25519VerificationKey2020"}],
        }));
        assert_eq!(status(run(&wrong_id, 30).await.unwrap_err()), 403);

        let mut no_method = request(NOW);
        let did = no_method.did.clone();
        no_method.did_document = Some(serde_json::json!({"id": did, "verificationMethod": []}));
        assert_eq!(status(run(&no_method, 30).await.unwrap_err()), 403);
    }

    #[tokio::test]
    async fn valid_handle_satisfies_the_gate_without_a_document() {
        let mut req = request(NOW);
        req.did_document = None;
        req.handle = Some("atlas".to_string());
        assert!(run(&req, 30).await.is_ok());
    }

    #[tokio::test]
    async fn invite_token_satisfies_the_gate_and_wrong_token_does_not() {
        let mut req = request(NOW);
        req.did_document = None;
        let digest = crate::config::invite_token_digest(Some("invite-123".to_string()));
        let g = RegistrationGate { invite_token_sha256: digest.as_deref(), ..gate(30) };
        let ok = precheck_offchain_registration(
            &RateLimiter::local_only(), &g, &req, Some("invite-123"), "203.0.113.7", NOW,
        ).await;
        assert!(ok.is_ok());
        let wrong = precheck_offchain_registration(
            &RateLimiter::local_only(), &g, &req, Some("invite-124"), "203.0.113.7", NOW,
        ).await.unwrap_err();
        assert_eq!(status(wrong), 403);
        // No invite configured: presenting one never satisfies the gate.
        let unconfigured = precheck_offchain_registration(
            &RateLimiter::local_only(), &gate(30), &req, Some("invite-123"), "203.0.113.7", NOW,
        ).await.unwrap_err();
        assert_eq!(status(unconfigured), 403);
    }

    #[tokio::test]
    async fn require_identity_doc_false_restores_bare_registration() {
        let mut req = request(NOW);
        req.did_document = None;
        let g = RegistrationGate { require_identity_doc: false, ..gate(30) };
        assert!(precheck_offchain_registration(
            &RateLimiter::local_only(), &g, &req, None, "203.0.113.7", NOW,
        ).await.is_ok());
    }

    #[tokio::test]
    async fn per_ip_rate_limit_is_independent_of_other_ips() {
        let limiter = RateLimiter::local_only();
        let req = request(NOW);
        let g = RegistrationGate { global_limit_per_minute: 100, per_ip_limit_per_minute: 1, ..gate(100) };
        assert!(precheck_offchain_registration(&limiter, &g, &req, None, "203.0.113.7", NOW).await.is_ok());
        let flooded = precheck_offchain_registration(&limiter, &g, &req, None, "203.0.113.7", NOW).await.unwrap_err();
        assert_eq!(status(flooded), 429);
        assert!(precheck_offchain_registration(&limiter, &g, &req, None, "203.0.113.8", NOW).await.is_ok(),
            "a different IP keeps its own budget");
    }

    #[test]
    fn client_ip_prefers_validated_forwarded_hop_and_falls_back() {
        let mut headers = axum::http::HeaderMap::new();
        headers.insert("x-forwarded-for", "203.0.113.7, 10.0.0.1".parse().unwrap());
        assert_eq!(client_ip(&headers, None), "203.0.113.7");
        headers.insert("x-forwarded-for", "not-an-ip; injected".parse().unwrap());
        let peer: std::net::SocketAddr = "198.51.100.9:443".parse().unwrap();
        assert_eq!(client_ip(&headers, Some(peer)), "198.51.100.9");
        assert_eq!(client_ip(&axum::http::HeaderMap::new(), None), "unknown");
    }
}

#[cfg(test)]
mod xns_availability_tests {
    use super::*;
    use crate::chain::ChainError;

    async fn elapsed() -> tokio::time::error::Elapsed {
        tokio::time::timeout(std::time::Duration::from_millis(1), std::future::pending::<()>())
            .await
            .unwrap_err()
    }

    #[tokio::test]
    async fn classify_covers_every_read_outcome() {
        assert_eq!(classify_onchain(None), OnchainHandleStatus::NotDeployed);
        assert_eq!(classify_onchain(Some(Ok(Ok(true)))), OnchainHandleStatus::Taken);
        assert_eq!(classify_onchain(Some(Ok(Ok(false)))), OnchainHandleStatus::Free);
        assert_eq!(
            classify_onchain(Some(Ok(Err(ChainError::MissingSingleton("XibalbaNameService"))))),
            OnchainHandleStatus::Unverified,
            "a failed read is never free and never taken"
        );
        assert_eq!(classify_onchain(Some(Err(elapsed().await))), OnchainHandleStatus::Unverified);
    }

    #[test]
    fn only_free_or_undeployed_is_claimable() {
        assert!(OnchainHandleStatus::Free.is_claimable());
        assert!(OnchainHandleStatus::NotDeployed.is_claimable());
        assert!(!OnchainHandleStatus::Taken.is_claimable());
        assert!(!OnchainHandleStatus::Unverified.is_claimable());
    }

    #[test]
    fn claim_gate_fails_closed() {
        assert!(onchain_permits_claim("atlas", OnchainHandleStatus::Free).is_ok());
        assert!(onchain_permits_claim("atlas", OnchainHandleStatus::NotDeployed).is_ok());
        assert!(matches!(
            onchain_permits_claim("atlas", OnchainHandleStatus::Taken),
            Err(AppError::HandleTaken(m)) if m.contains("on-chain")
        ));
        let unverified = onchain_permits_claim("atlas", OnchainHandleStatus::Unverified).unwrap_err();
        assert!(matches!(unverified, AppError::ServiceUnavailable(_)));
        assert_eq!(
            axum::response::IntoResponse::into_response(unverified).status(),
            axum::http::StatusCode::SERVICE_UNAVAILABLE
        );
    }

    // ---- claim authentication (verify_xns_claim_request, before any DB write) ----

    const CLAIM_NOW: i64 = 1_800_000_000;

    fn claim_agent(seed: u8) -> (ed25519_dalek::SigningKey, String, String) {
        use sha2::Digest as _;
        let sk = ed25519_dalek::SigningKey::from_bytes(&[seed; 32]);
        let pk = sk.verifying_key().to_bytes();
        let did = format!("did:integrity:{}", hex::encode(sha2::Sha256::digest(pk)));
        (sk, did, hex::encode(pk))
    }

    fn claim_request(seed: u8, handle: &str, ts: i64) -> ClaimXnsHandleRequest {
        use ed25519_dalek::Signer as _;
        let (sk, did, pk) = claim_agent(seed);
        let sig = hex::encode(
            sk.sign(&crate::offchain_registration::xns_claim_signing_message(
                &did, handle, &pk, ts,
            ))
            .to_bytes(),
        );
        ClaimXnsHandleRequest {
            agent_id: did,
            handle: handle.to_string(),
            ed25519_pubkey_hex: Some(pk),
            pubkey_multibase: None,
            timestamp: Some(ts),
            signature: Some(sig),
        }
    }

    fn claim_status(req: &ClaimXnsHandleRequest) -> u16 {
        match verify_xns_claim_request(req, CLAIM_NOW) {
            Ok(()) => 200,
            Err(e) => axum::response::IntoResponse::into_response(e).status().as_u16(),
        }
    }

    #[test]
    fn claim_valid_proof_accepted() {
        assert_eq!(claim_status(&claim_request(7, "atlas", CLAIM_NOW)), 200);
    }

    #[test]
    fn claim_without_proof_rejected_401() {
        let (_, did, _) = claim_agent(7);
        let req = ClaimXnsHandleRequest {
            agent_id: did,
            handle: "atlas".to_string(),
            ed25519_pubkey_hex: None,
            pubkey_multibase: None,
            timestamp: None,
            signature: None,
        };
        assert_eq!(claim_status(&req), 401);
        // Partial proof (signature but no pubkey/timestamp) is still unauthenticated.
        let mut partial = claim_request(7, "atlas", CLAIM_NOW);
        partial.ed25519_pubkey_hex = None;
        assert_eq!(claim_status(&partial), 401);
    }

    #[test]
    fn claim_wrong_signer_rejected_401() {
        use ed25519_dalek::Signer as _;
        let mut req = claim_request(7, "atlas", CLAIM_NOW);
        let (attacker, _, _) = claim_agent(9);
        req.signature = Some(hex::encode(
            attacker
                .sign(&crate::offchain_registration::xns_claim_signing_message(
                    &req.agent_id,
                    "atlas",
                    req.ed25519_pubkey_hex.as_deref().unwrap(),
                    CLAIM_NOW,
                ))
                .to_bytes(),
        ));
        assert_eq!(claim_status(&req), 401);
    }

    #[test]
    fn claim_stale_timestamp_rejected_401() {
        let req = claim_request(7, "atlas", CLAIM_NOW - 301);
        assert_eq!(claim_status(&req), 401);
    }

    #[test]
    fn claim_proof_for_different_handle_rejected_401() {
        let mut req = claim_request(7, "atlas", CLAIM_NOW);
        req.handle = "other".to_string();
        assert_eq!(claim_status(&req), 401);
    }

    #[test]
    fn status_serializes_snake_case_for_clients() {
        assert_eq!(serde_json::to_string(&OnchainHandleStatus::NotDeployed).unwrap(), "\"not_deployed\"");
        assert_eq!(serde_json::to_string(&OnchainHandleStatus::Unverified).unwrap(), "\"unverified\"");
    }
}

// ── Registration v3: on-chain path (spec Part 3 proof kind 1, plan PR 4.3) ──────────────────

/// Body of `POST /v1/agent/{id}/onchain/attestation`: the typed `RegisterAgent` fields (minus
/// `pubkey`, which is the key this Oracle already holds for the DID) and the agent's Ed25519
/// signature over the EIP-712 digest of exactly these fields.
#[derive(Debug, Deserialize, ToSchema)]
pub struct OnchainAttestationRequest {
    /// The address that will control the record (and submits `register`).
    pub guardian: String,
    /// Optional `SovereignAgent` to bind as actor. Omitted or zero = existence-only record.
    #[serde(default)]
    pub actor: Option<String>,
    /// `bytes32` domain id, required by the contract when `actor` is set. Omitted = zero.
    #[serde(default)]
    pub domain_id: Option<String>,
    /// Optional metadata URI; the digest commits to `keccak256(bytes(uri))`.
    #[serde(default)]
    pub uri: String,
    /// Unix seconds; must be in the future and at most 24 h ahead.
    pub deadline: u64,
    /// Hex Ed25519 signature (64 bytes) over the raw 32-byte EIP-712 `RegisterAgent` digest.
    pub signature: String,
}

#[derive(Debug, Serialize, ToSchema)]
pub struct OnchainAttestationResponse {
    pub agent_id: String,
    /// The EIP-712 digest the Oracle computed and signed (equals `AgentRegistry.registerDigest`).
    pub digest: String,
    /// 65-byte `r || s || v` ECDSA signature over `digest`: the `proof` argument of `register`.
    pub attestation: String,
    pub attester: String,
    /// Always 1 (oracle attestation): the `proofKind` argument of `register`.
    pub proof_kind: u8,
    pub chain_id: u64,
    pub agent_registry: String,
    /// The `pubkey` argument of `register`: the Ed25519 key registered off-chain.
    pub pubkey: String,
    pub guardian: String,
    pub actor: String,
    pub domain_id: String,
    pub uri: String,
    pub deadline: u64,
}

/// An agent's `AgentRegistry` record as last synced (`agent_onchain_records`).
#[derive(Debug, Clone, Serialize, ToSchema)]
pub struct OnchainRecordDto {
    pub agent_id: String,
    pub chain_id: i64,
    pub agent_registry: String,
    pub pubkey: String,
    pub guardian: String,
    /// The bound `SovereignAgent`, or `null` for an existence-only record.
    pub actor: Option<String>,
    pub domain_id: String,
    pub uri: String,
    /// Unix seconds.
    pub registered_at: i64,
    /// Unix seconds; `null` while active.
    pub retired_at: Option<i64>,
    /// 1 = oracle attestation, 2 = ed25519.
    pub proof_kind: i16,
    pub active: bool,
    /// An active record with a bound actor.
    pub settlement_eligible: bool,
    /// The block the record was read at.
    pub synced_block: i64,
    pub synced_at: chrono::DateTime<Utc>,
}

impl From<db::AgentOnchainRecordRow> for OnchainRecordDto {
    fn from(row: db::AgentOnchainRecordRow) -> Self {
        let settlement_eligible =
            crate::onchain_registration::settlement_eligible(row.retired_at, row.actor.as_deref());
        Self {
            agent_id: row.agent_id,
            chain_id: row.chain_id,
            agent_registry: row.registry_address,
            pubkey: format!("0x{}", hex::encode(&row.pubkey)),
            guardian: row.guardian,
            active: row.retired_at.is_none(),
            actor: row.actor,
            domain_id: row.domain_id,
            uri: row.uri,
            registered_at: row.registered_at,
            retired_at: row.retired_at,
            proof_kind: row.proof_kind,
            settlement_eligible,
            synced_block: row.synced_block,
            synced_at: row.synced_at,
        }
    }
}

/// How far ahead an attestation's deadline may be. The contract enforces the deadline; this
/// bounds how long a leaked (agent signature, attestation) pair stays usable.
const MAX_ATTESTATION_DEADLINE_SECS: u64 = 24 * 60 * 60;

fn parse_address_field(name: &str, value: &str) -> Result<Address, AppError> {
    Address::from_str(value).map_err(|_| AppError::BadRequest(format!("{name} must be a 20-byte hex address")))
}

/// Per-DID, per-route counter on the registration budget. Both routes cost an RPC read or a
/// signature, so neither is unmetered.
async fn onchain_rate_limit_check(state: &AppState, kind: &str, id: &str) -> Result<(), AppError> {
    let window = Utc::now().timestamp() / 60;
    let count = state.rate_limiter.hit(&format!("ratelimit:onchain:{kind}:{id}"), window).await;
    if count > state.config.registration_rate_limit_per_minute as i64 {
        return Err(AppError::RateLimited);
    }
    Ok(())
}

/// Oracle attestation for `AgentRegistry.register` (proof kind 1). Requires an existing
/// off-chain registration whose Ed25519 key is the one that signed the digest; the Oracle
/// computes the digest itself and returns its attester signature over that same digest.
#[utoipa::path(
    post,
    path = "/v1/agent/{id}/onchain/attestation",
    params(("id" = String, Path, description = "Agent DID (did:integrity:<64 hex>)")),
    request_body = OnchainAttestationRequest,
    responses(
        (status = 200, description = "Attestation issued", body = OnchainAttestationResponse),
        (status = 400, description = "Malformed DID, address, domain id, signature, or deadline out of range"),
        (status = 401, description = "Signature is not by the DID's registered key over these fields"),
        (status = 404, description = "No off-chain registration for this DID"),
        (status = 409, description = "The off-chain row holds no Ed25519 key, or a key that does not match the DID"),
        (status = 429, description = "Per-DID rate limit exceeded"),
        (status = 503, description = "This Oracle has no attester key or no AgentRegistry deployment"),
    ),
    tag = "agents",
)]
pub async fn onchain_attestation(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Json(req): Json<OnchainAttestationRequest>,
) -> Result<Json<OnchainAttestationResponse>, AppError> {
    use crate::onchain_registration::{self as v3, AttestError, RegisterFields};

    let fingerprint = v3::fingerprint_of_did(&id)
        .ok_or_else(|| AppError::BadRequest("did must be 'did:integrity:' followed by 64 lowercase hex".into()))?;
    onchain_rate_limit_check(&state, "attestation", &id).await?;
    let attester = state
        .config
        .attester
        .as_ref()
        .ok_or_else(|| AppError::ServiceUnavailable("attester key is not configured on this Oracle".into()))?;
    let registry = state
        .chain
        .agent_registry_address()
        .ok_or_else(|| AppError::ServiceUnavailable("AgentRegistry is not in this Oracle's deployments file".into()))?;

    let guardian = parse_address_field("guardian", &req.guardian)?;
    if guardian.is_zero() {
        return Err(AppError::BadRequest("guardian must not be the zero address".into()));
    }
    let actor = match req.actor.as_deref() {
        Some(a) => parse_address_field("actor", a)?,
        None => Address::ZERO,
    };
    let domain_id = match req.domain_id.as_deref() {
        Some(d) => alloy::primitives::B256::from_str(d)
            .map_err(|_| AppError::BadRequest("domain_id must be 32 bytes of hex".into()))?,
        None => alloy::primitives::B256::ZERO,
    };
    let now = Utc::now().timestamp().max(0) as u64;
    if req.deadline <= now || req.deadline > now + MAX_ATTESTATION_DEADLINE_SECS {
        return Err(AppError::BadRequest(format!(
            "deadline must be in the future and at most {MAX_ATTESTATION_DEADLINE_SECS} s ahead"
        )));
    }

    // The key is the one this Oracle already holds for the DID, never one from the request.
    let row = db::get_agent(&state.pool, &id).await?.ok_or_else(|| {
        AppError::AgentNotFound(format!(
            "{id} has no off-chain registration (POST /v1/agent/register/offchain first)"
        ))
    })?;
    let pubkey = row
        .ed25519_pubkey
        .ok_or_else(|| AppError::IdentityConflict("the off-chain row holds no ed25519 key".into()))?;
    if pubkey.len() != 32 || !v3::pubkey_matches_fingerprint(&pubkey, &fingerprint) {
        return Err(AppError::IdentityConflict("the off-chain ed25519 key does not match the DID".into()));
    }

    let chain_id = state.chain.chain_id();
    let fields = RegisterFields {
        pubkey: alloy::primitives::B256::from_slice(&pubkey),
        guardian,
        actor,
        domain_id,
        uri: req.uri.clone(),
        deadline: req.deadline,
    };
    let digest = v3::register_digest(chain_id, registry, &fields);
    v3::verify_agent_signature(&pubkey, &digest, &req.signature).map_err(|e| match e {
        AttestError::MalformedSignature => AppError::BadRequest(e.to_string()),
        AttestError::BadSignature => AppError::ProofRejected(e.to_string()),
    })?;
    let attestation = v3::attest(attester, &digest).map_err(|e| AppError::Internal(anyhow::anyhow!(e)))?;

    Ok(Json(OnchainAttestationResponse {
        agent_id: id,
        digest: format!("{digest:#x}"),
        attestation: format!("0x{}", hex::encode(attestation)),
        attester: format!("{:#x}", attester.address()),
        proof_kind: v3::PROOF_KIND_ATTESTATION,
        chain_id,
        agent_registry: format!("{registry:#x}"),
        pubkey: format!("0x{}", hex::encode(&pubkey)),
        guardian: format!("{guardian:#x}"),
        actor: format!("{actor:#x}"),
        domain_id: format!("{domain_id:#x}"),
        uri: req.uri,
        deadline: req.deadline,
    }))
}

/// Reads the agent's record from `AgentRegistry` and upserts `agent_onchain_records`. The
/// chain is the only source: the request body is never read, so a forged actor or guardian
/// in it has no effect. A fingerprint with no on-chain record writes nothing (404).
#[utoipa::path(
    post,
    path = "/v1/agent/{id}/onchain/sync",
    params(("id" = String, Path, description = "Agent DID (did:integrity:<64 hex>)")),
    responses(
        (status = 200, description = "Record synced (idempotent)", body = OnchainRecordDto),
        (status = 400, description = "Malformed DID"),
        (status = 404, description = "The fingerprint is not registered on-chain; nothing written"),
        (status = 429, description = "Per-DID rate limit exceeded"),
        (status = 502, description = "AgentRegistry could not be read"),
        (status = 503, description = "This Oracle has no AgentRegistry deployment"),
    ),
    tag = "agents",
)]
pub async fn onchain_sync(
    State(state): State<AppState>,
    Path(id): Path<String>,
) -> Result<Json<OnchainRecordDto>, AppError> {
    use crate::onchain_registration as v3;

    let fingerprint = v3::fingerprint_of_did(&id)
        .ok_or_else(|| AppError::BadRequest("did must be 'did:integrity:' followed by 64 lowercase hex".into()))?;
    onchain_rate_limit_check(&state, "sync", &id).await?;
    let registry = state
        .chain
        .agent_registry_address()
        .ok_or_else(|| AppError::ServiceUnavailable("AgentRegistry is not in this Oracle's deployments file".into()))?;

    let (block, record) = state.chain.resolve_agent_record(fingerprint).await?;
    if record.registeredAt == 0 {
        return Err(AppError::AgentNotFound(format!("{id} is not registered on-chain")));
    }
    if !v3::pubkey_matches_fingerprint(record.pubkey.as_slice(), &fingerprint) {
        // The contract guarantees this; a mismatch means the binding or the registry is wrong.
        return Err(AppError::Internal(anyhow::anyhow!("AgentRegistry returned a record whose pubkey does not hash to {id}")));
    }

    let row = db::upsert_agent_onchain_record(
        &state.pool,
        &db::NewAgentOnchainRecord {
            agent_id: id,
            chain_id: state.chain.chain_id() as i64,
            registry_address: format!("{registry:#x}"),
            pubkey: record.pubkey.to_vec(),
            guardian: format!("{:#x}", record.guardian),
            actor: (!record.actor.is_zero()).then(|| format!("{:#x}", record.actor)),
            domain_id: format!("{:#x}", record.domainId),
            uri: record.uri.clone(),
            registered_at: record.registeredAt as i64,
            retired_at: (record.retiredAt != 0).then_some(record.retiredAt as i64),
            proof_kind: record.proofKind as i16,
            synced_block: block as i64,
        },
    )
    .await?;
    Ok(Json(row.into()))
}
