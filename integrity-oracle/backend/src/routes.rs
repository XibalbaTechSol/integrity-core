//! Route table. Kept separate from `handlers.rs` (pure path -> handler wiring, no logic)
//! so the shape of the API surface is readable in one place.

use axum::http::{header, HeaderValue, Method};
use axum::routing::{get, post};
use axum::Router;
use tower_http::cors::{AllowOrigin, CorsLayer};
use tower_http::trace::TraceLayer;

use crate::handlers;
use crate::stream;
use crate::subjects;
use crate::AppState;

/// CORS from `CORS_ALLOWED_ORIGINS` (config.rs): `*` only outside production,
/// credentials never combined with a wildcard, methods/headers restricted to
/// what the API actually uses (previously `CorsLayer::permissive()`).
fn cors_layer(origins: &[String]) -> CorsLayer {
    let layer = CorsLayer::new()
        .allow_methods([Method::GET, Method::POST, Method::OPTIONS])
        .allow_headers([header::CONTENT_TYPE, header::AUTHORIZATION]);
    if origins.iter().any(|o| o == "*") {
        layer.allow_origin(AllowOrigin::any())
    } else {
        let parsed: Vec<HeaderValue> = origins
            .iter()
            .filter_map(|o| o.parse::<HeaderValue>().ok())
            .collect();
        layer.allow_origin(AllowOrigin::list(parsed)).allow_credentials(true)
    }
}

pub fn router(state: AppState) -> Router {
    let cors = cors_layer(&state.config.cors_allowed_origins);
    Router::new()
        .route("/v1/stream", get(stream::stream_events))
        .route("/v1/agent/{id}/stream", get(stream::stream_agent))
        // Scheduled for removal (registration v3 PR 4.6). Every hit is logged at WARN under
        // `legacy_route` so the owner's caller-window check has evidence; see legacy_access.rs.
        .route(
            "/v1/agent/register",
            post(handlers::register_agent).layer(axum::middleware::from_fn(crate::legacy_access::log_legacy_hit)),
        )
        .route(
            "/v1/agent/register/offchain",
            post(handlers::register_agent_offchain)
                .layer(axum::middleware::from_fn(handlers::resolve_client_ip)),
        )
        // Identity v2 subjects (four role-separated keys, signed envelopes, durable
        // memory-root gate). Ported from the Python oracle so `integrity init`
        // registers against this canonical Rust deployment, not only Python.
        // Schema: migrations/0028_subjects.sql. See subjects.rs.
        .route("/v1/subject/challenge", post(subjects::issue_challenge))
        .route("/v1/subject/register", post(subjects::register_subject))
        .route("/v1/subject/{subject}", get(subjects::resolve_subject))
        .route("/v1/subject/{subject}/rotate", post(subjects::rotate_subject))
        .route("/v1/agent/{id}", get(handlers::get_agent))
        // Registration v3 on-chain path (PR 4.3). Additive: the legacy /v1/agent/register stays.
        .route("/v1/agent/{id}/onchain/attestation", post(handlers::onchain_attestation))
        .route("/v1/agent/{id}/onchain/sync", post(handlers::onchain_sync))
        .route("/v1/agents", get(handlers::list_agents))
        .route("/v1/agents/snapshot", get(handlers::agent_directory_snapshot))
        .route("/v1/xns/available/{handle}", get(handlers::xns_available))
        .route("/v1/xns/handle/{handle}", get(handlers::xns_resolve))
        .route("/v1/xns/claim", post(handlers::xns_claim))
        .route("/v1/agent/{id}/ais", get(handlers::get_ais))
        .route(
            "/v1/agent/{id}/erc8004",
            get(handlers::get_erc8004_identity).post(handlers::link_erc8004_identity),
        )
        .route(
            "/v1/agent/{id}/reconciliation",
            get(handlers::get_intent_outcome_reconciliation),
        )
        .route(
            "/v1/agent/{id}/anchoring-coverage",
            get(handlers::get_agent_anchoring_coverage),
        )
        // Verification Ladder (rungs 2/3). The challenge endpoint issues a
        // server-generated nonce; the verify endpoint resolves DNS itself over DoH
        // and checks the signature with the pubkey from registration -- nothing in
        // the request body influences the verdict except which domain to inspect.
        .route("/v1/agent/{id}/verify", get(handlers::get_verifications))
        .route("/v1/agent/{id}/verify/dns/challenge", post(handlers::request_dns_challenge))
        .route("/v1/agent/{id}/verify/dns", post(handlers::verify_dns))
        // Same rung as DNS, against a namespace an agent can write to via API --
        // which is what makes climbing the ladder automatable end to end.
        .route("/v1/agent/{id}/verify/github/challenge", post(handlers::request_github_challenge))
        .route("/v1/agent/{id}/verify/github", post(handlers::verify_github))
        // Rung 3: remote TEE attestation. Categorically stronger than rungs 1-2 --
        // proves the key lives in measured enclave hardware, not merely that an
        // identifier is controlled.
        .route("/v1/agent/{id}/verify/tee/challenge", post(handlers::request_tee_challenge))
        .route("/v1/agent/{id}/verify/tee", post(handlers::verify_tee))
        // Provider-neutral KYC: the provider may be a self-hosted open-source stack,
        // but its receipt must chain to an operator-configured Ed25519 trust root.
        .route("/v1/agent/{id}/verify/kyc/challenge", post(handlers::request_kyc_challenge))
        .route("/v1/agent/{id}/verify/kyc", post(handlers::verify_kyc_receipt))
        // Any earned rung can be withdrawn immediately by the agent whose
        // registered Ed25519 key signs a fresh server-issued challenge.
        .route("/v1/agent/{id}/verify/{verification_id}/revoke/challenge", post(handlers::request_verification_revocation_challenge))
        .route("/v1/agent/{id}/verify/{verification_id}/revoke", post(handlers::revoke_verification))
        .route("/v1/agent/{id}/ais/history", get(handlers::get_ais_history))
        .route("/v1/agent/{id}/compliance", get(handlers::get_compliance))
        .route("/v1/agent/{id}/wallet", get(handlers::get_wallet))
        .route("/v1/agent/{id}/telemetry", get(handlers::get_telemetry_history))
        .route("/v1/agent/{id}/telemetry/volume", get(handlers::get_telemetry_volume))
        .route("/v1/agent/{id}/otel/volume", get(handlers::get_otel_volume))
        .route("/v1/agent/{id}/usage", get(handlers::get_agent_usage))
        .route("/v1/agent/{id}/events", get(handlers::get_agent_events))
        .route("/v1/agent/{id}/otel/traces", get(handlers::get_recent_traces))
        .route("/v1/agent/{id}/traces", get(handlers::get_traces))
        .route("/v1/traces/{trace_id}", get(handlers::get_trace_tree))
        .route("/v1/telemetry/ingest", post(handlers::ingest_telemetry))
        .route("/v1/audit/ingest", post(handlers::ingest_audit_log))
        .route("/v1/audit/effect", post(handlers::submit_audit_effect))
        .route("/v1/audit/invocation/{invocation_id}", get(handlers::get_audit_invocation_join))
        .route("/v1/audit/intent/{intended_state_hash}", get(handlers::get_audit_intent_join))
        .route("/v1/audit/anchor", post(handlers::ingest_anchor_events))
        .route("/v1/memory/profile", post(handlers::register_memory_profile))
        .route("/v1/memory/anchor", get(handlers::get_memory_anchors).post(handlers::create_memory_anchor))
        .route("/v1/shield/policy-token", post(handlers::create_shield_policy_token))
        .route("/v1/shield/observation", post(handlers::ingest_shield_observation))
        .route("/v1/agent/{id}/provenance", get(handlers::get_provenance))
        .route("/v1/agent/{id}/baas", get(handlers::get_agent_baas))
        .route("/v1/agent/{id}/vc", get(handlers::get_agent_vc))
        .route("/v1/agent/{id}/handle", get(handlers::get_agent_handle))
        .route("/v1/xns/resolve", get(handlers::get_xns_resolve))
        .route("/v1/shield/unregistered-agents", get(handlers::get_unregistered_agents))
        .route("/v1/benchmarks", get(handlers::get_benchmarks))
        .route("/v1/audit-log", get(handlers::get_audit_log))
        .route("/v1/leaderboard", get(handlers::get_leaderboard))
        .route("/healthz", get(|| async { "ok" }))
        .layer(TraceLayer::new_for_http())
        .layer(cors)
        .with_state(state)
}
