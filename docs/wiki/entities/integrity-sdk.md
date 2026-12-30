---
title: integrity-sdk
created: 2026-07-07
updated: 2026-12-14
type: entity
tags: [sdk, identity, metrics, infrastructure, policy-packs, control-layer, billing]
confidence: high
source_files:
  - integrity-sdk/integrity_sdk/registration_offchain.py
  - integrity-sdk/integrity_sdk/wallet.py
  - integrity-sdk/integrity_sdk/chain.py
  - integrity-sdk/integrity_sdk/bcc.py
  - integrity-sdk/integrity_sdk/client.py
  - integrity-sdk/integrity_sdk/batcher.py
  - integrity-sdk/integrity_sdk/core/packs.py
  - integrity-sdk/integrity_sdk/core/pack_distribution.py
  - integrity-sdk/integrity_sdk/core/decision.py
  - integrity-sdk/integrity_sdk/core/ais_local.py
  - integrity-sdk/integrity_sdk/billing/__init__.py
  - integrity-sdk/integrity_sdk/billing/stripe_gateway.py
  - integrity-sdk/integrity_sdk/billing/ledger.py
  - integrity-sdk/integrity_sdk/telemetry/mlflow_tracing.py
  - integrity-sdk/integrity_sdk/telemetry/derive.py
  - integrity-sdk/integrity_sdk/telemetry/tracing.py
  - integrity-sdk/integrity_sdk/telemetry/intent.py
  - integrity-sdk/integrity_sdk/telemetry/metrics.py
  - integrity-sdk/integrity_sdk/integrations/openai_integrity.py
  - integrity-sdk/integrity_sdk/integrations/langchain_callback.py
  - integrity-sdk/integrity_sdk/security/redactor.py
  - integrity-sdk/integrity_sdk/evidence_anchor.py
  - integrity-sdk/tests/test_evidence_anchor.py
  - integrity-sdk/integrity_sdk/hook_runner.py
  - integrity-sdk/tests/unit/test_hook_runner.py
  - integrity-sdk/integrity_sdk/memory.py
  - integrity-sdk/integrity_sdk/posttool_report.py
  - integrity-sdk/integrity_sdk/ontology.py
  - integrity-sdk/integrity_sdk/harness_hooks.py
  - integrity-sdk/integrity_sdk/agent_runtime.py
  - integrity-sdk/integrity_sdk/did.py
  - integrity-sdk/integrity_sdk/identity_registry.py
  - integrity-sdk/integrity_sdk/integrity.py
  - integrity-sdk/integrity_sdk/telemetry/envelope.py
  - integrity-sdk/integrity_sdk/telemetry/privacy.py
  - integrity-sdk/integrity_sdk/telemetry/local_store.py
  - integrity-sdk/integrity_sdk/telemetry/delivery.py
  - integrity-sdk/integrity_sdk/telemetry/transports.py
  - integrity-sdk/integrity_sdk/integrations/cortex.py
---


The primary developer SDK for building autonomous agents on top of Integrity Protocol (Python 3.12+). It provides the complete toolkit to give an AI agent a self-sovereign cryptographic identity, compile and load [Policy Packs](policy-packs.md), intercept tool calls via [BCC pre-execution hooks](../concepts/bcc.md), stream privacy-preserving OpenTelemetry, and calculate local metrology.
become a self-sovereign, on-chain, reputation-bearing participant.

> **Current architecture notes (HEAD):** v2 subject identity (`integrity_sdk/identity/`, four role keys, `agent.did.json` v2) exists alongside legacy key-DIDs; subject registration routes exist only in the Python oracle (see [integrity-oracle](integrity-oracle.md)). Markets/ZK prover surfaces were removed — any market/ZK sections below are historical. AIS exists in three implementations pinned by test vectors: Rust `scoring-core` (authoritative), Python oracle port, and SDK `core/ais_reward.py`/`ais_local.py` (local feedback).

## Table of contents

- [Dependency boundary](#dependency-boundary)
- [Two keypairs](#two-keypairs)
- [Self-sovereign registration](#self-sovereign-registration)
- [Registration preflight and personal domains](#registration-preflight-and-personal-domains)
- [Telemetry: OpenTelemetry + MLflow, unified](#telemetry-opentelemetry-mlflow-unified)
- [Pre-execution intent capture (telemetry/intent.py, added 2026-07-11)](#pre-execution-intent-capture-telemetry-intent-py-added-2026-07-11)
- [Two dangling-reference gaps, closed 2026-07-11](#two-dangling-reference-gaps-closed-2026-07-11)
- [Telemetry integrations and privacy defaults, 2026-09-15](#telemetry-integrations-and-privacy-defaults-2026-09-15)
- [PHI/PII redaction](#phi-pii-redaction)
- [Also](#also)
- [ERC-8004 public passport bridge](#erc-8004-public-passport-bridge)
- [Shared Billing Gateway (billing/, added 2026-11-13)](#shared-billing-gateway-billing-added-2026-11-13)
- [MCP server deprecation (removed in e1bf9ff3)](#mcp-server-deprecation-removed-in-e1bf9ff3)
- [Harness-neutral runtime (agentruntime.py, added 2026-09-14)](#harness-neutral-runtime-agentruntime-py-added-2026-09-14)
- [One-line SDK façade and canonical identity registry](#one-line-sdk-fa-ade-and-canonical-identity-registry)
- [Universal telemetry envelope, transports, and delivery](#universal-telemetry-envelope-transports-and-delivery)
- [Privacy policy and retention](#privacy-policy-and-retention)
- [Persistent Memory Bridge (memory.py, added 2026-07-30)](#persistent-memory-bridge-memory-py-added-2026-07-30)
- [evidenceanchor.py, added 2026-10-05 (B4)](#evidenceanchor-py-added-2026-10-05-b4)
- [hookrunner.py: harness PreToolUse gate client (B3; Shield gate added 2026-10-06, B2)](#hookrunner-py-harness-pretooluse-gate-client-b3-shield-gate-added-2026-10-06-b2)
- [OPA refusals carry OPA's own compiler errors (2026-10-24)](#opa-refusals-carry-opa-s-own-compiler-errors-2026-10-24)
- [Shared decision-contract vectors (B2 stage 4, 2026-10-11)](#shared-decision-contract-vectors-b2-stage-4-2026-10-11)
- [Ontology hook projections (2026-12-14, opt-in extra)](#ontology-hook-projections-2026-12-14-opt-in-extra)
- [Binding an actor to an existing record (2026-12-25)](#binding-an-actor-to-an-existing-record-2026-12-25)
- [Ontology v0.8.0 migration (2026-12-28)](#ontology-v0-8-0-migration-2026-12-28)

## Dependency boundary

The default SDK install is core-only: cryptography, DID/base58, JCS, Merkle hashing, signed
packs, receipts, and YAML manifests. Chain, registration, telemetry, hook, and HTTP connector
packages are opt-in through `integrity-sdk[connector]`; framework integrations remain separate
extras. The full suite is validated with the connector and MLflow extras rather than relying on
transitive base dependencies.

## Two keypairs

- **DID key** (`did.py`) — Ed25519, `did:integrity:<sha256(pubkey)>`, signs
  [BCC commitments](../concepts/bcc.md) and telemetry.
- **EVM wallet** (`wallet.py`) — secp256k1, encrypted V3 keystore, signs on-chain
  deploys. Bound to the DID via a CAIP-10 `blockchainAccountId` verification
  method (`attach_evm_account`).

## Self-sovereign registration

`registration.register_agent(...)` runs the full on-chain
[primitive-deploy sequence](../concepts/agent-primitives.md) — fund → mint ITK →
deploy `SovereignAgent` + `StateAnchor` → grant anchor role via `execute` →
`registerPrimitives` → POST to the [oracle](integrity-oracle.md) for independent
on-chain re-verification. Proven against a live anvil chain running the real
`Deploy.s.sol` (`tests/test_registration.py`, `skip_oracle_registration=True`,
on-chain steps only).

**Fixed 2026-08-19**: the already-registered DID idempotency path now checks
`StateAnchor.latestRoot()` before posting to the oracle. If the DID resolves but
the existing StateAnchor has no genesis memory root, `register_agent()` anchors
the genesis root first; if that anchoring fails, it raises `RegistrationError`
and does not POST to the oracle, preventing an avoidable oracle-side
`MemoryNotInitialized` rejection from being reported as a successful SDK
registration handoff. If the root is already non-zero, the SDK skips re-anchoring
and proceeds with the idempotent oracle registration POST.

## Registration preflight and personal domains

`preflight_register_agent(...)` is a read-only dry run for the on-chain conditions
that would otherwise fail late: Remote Procedure Call reachability, deployment-file loading, registrar role,
funding, and domain existence/joinability. Oracle reachability is reported but does
not make `PreflightResult.ok` false because callers may intentionally use
`skip_oracle_registration=True`.

`register_agent(..., auto_register_domain=True)` may create only the deterministic
personal domain `<agent_id>.integrity`, in open mode and owned by the agent wallet.
It never auto-claims a shared or arbitrary domain; missing non-personal domains and
permissioned domains without approval fail before primitive deployment gas is spent.

**Fixed 2026-07-09**: the final oracle POST (step 11) used to send
`{"agent_id": ..., "did_document": ..., "primitives": registration.to_dict()}`,
which 422'd against the oracle's real `RegisterAgentRequest` struct
(`integrity-oracle/backend/src/handlers.rs`) — that struct requires a `did`
field (not `agent_id`) and at least one of `ed25519_pubkey_hex` /
`eth_address_hex` (400 if both absent). Never caught before because every
existing test passed `skip_oracle_registration=True`. Now sends
`{"did", "did_document", "primitives": {the 7 PrimitiveSetDto fields only},
"ed25519_pubkey_hex", "eth_address_hex"}`, matching the oracle's struct
field-for-field (documented in `docs/INTERFACE_CONTRACT.md` §6.3). Proven
end-to-end (register without `skip_oracle_registration` → agent visible via a
real `GET /v1/agents`) by the new opt-in `tests/test_registration_oracle_e2e.py`
(`ORACLE_E2E=1`, spins up a real `cargo run` oracle + ephemeral Postgres/Redis
via Docker against the same real anvil chain).

## Telemetry: OpenTelemetry + MLflow, unified

`telemetry/mlflow_tracing.py` configures MLflow GenAI tracing (`@mlflow.trace`,
`openai`/`langchain` autolog) to export **through** OpenTelemetry, so one OTLP
collector sees both the SDK's own spans and MLflow's auto-captured GenAI spans.
`telemetry/derive.py` extracts the four [AIS](../concepts/ais.md) input signals
(real Shannon entropy, grounding, log-scaled token "sacrifice", compliance) from
those spans; the oracle owns the final formula. See
[local metrology](../concepts/local-metrology.md) for the exact derivations.
`client.py` batches and POSTs to the oracle.

The SDK currently emits signed telemetry schema v2. The Oracle accepts through v3,
where structural span validation begins; until the SDK emission constant is raised,
ordinary SDK batches do not claim that v3 validation profile.

## Pre-execution intent capture (`telemetry/intent.py`, added 2026-07-11)

`invoke_intent` (also `client.invoke_intent(...)`, pre-bound) is the OTel
counterpart to `bcc.build_bcc_commitment`: builds and signs the real BCC
commitment (unchanged, single source of truth), opens a real
`integrity.invoke_intent` span *before* the caller's execution code runs
(temporally prior, not retrofitted after the fact — the whole point of a
pre-execution gate), and records a `trace_run`-shaped entry that rides the
same `flush_telemetry` pipeline `traceable` already uses. Each invocation also carries
a signed, canonical non-nil UUID `invocation_id`, distinct from the content-addressed
`intent_id`, to correlate the intent with append-only post-tool effect evidence.
`intent_id` reuses
the commitment's own `intended_state_hash` rather than minting a second ID
space. `IntentInvocation.record_outcome(actual_action)` runs a tier-1
(deterministic, structural tool-name+args diff — see
`compare_planned_to_actual`) plan-adherence check and records it via the
newly-wired `record_metric` escape hatch (see below). Tiers 2/3 (semantic
similarity, sampled LLM-judge) are explicitly NOT built — deferred, not
silently dropped; see the module's own docstring.

## Two dangling-reference gaps, closed 2026-07-11

`telemetry/metrics.py`'s `MetricsRegistry` was fully built (an open-ended
named-metric recording API, documented as attaching to the outgoing
telemetry envelope) but never actually instantiated by `IntegrityClient` —
the exact same "referenced but the referencing code was never written"
pattern `client.py`'s own docstring already describes fixing for
`tracing.py`/`bcc.py`/`derive.py`, just missed for this one module. Now
wired: `client.record_metric`/`define_metric`, drained into `otel_spans` on
every `flush_telemetry`.

**A more severe version of the same pattern, also closed 2026-07-11:**
`flush_telemetry` was sending a request the real oracle could never accept —
confirmed via `integrity-oracle`'s own real-HTTP e2e test, which hand-builds
its request in the *correct* shape. Two independent breaks: `otel_spans`
was sent as a JSON object (`{"telemetry": [...], "trace_runs": [...]}`)
against an oracle schema requiring a JSON array, and `signature` was sent as
`None` against a required, cryptographically-*verified* `String` field (the
in-code comment claiming "the handler currently treats the signature as
optional" was simply wrong). This means **every telemetry flush this SDK
ever sent to a real oracle before this fix would have been rejected before
the handler even ran.** Fixed: `otel_spans` is now one flat, tagged array;
`IntegrityClient` accepts an optional `keypair=`/`bcc_nonce_store=` at
construction and, when present, signs the canonical envelope for real
(matching `integrity-oracle`'s `crypto::canonical_json_bytes` — which
itself needed a matching fix, see [integrity-oracle](integrity-oracle.md),
for non-ASCII content to verify correctly). Without a keypair, flush still
sends a (now honestly-rejected, not silently-malformed) empty signature.

## Telemetry integrations and privacy defaults, 2026-09-15

`integrations/openai_integrity.py` and `integrations/langchain_callback.py`
both gained real, previously-uncaptured operational metadata the
underlying provider already returns: `model_requested`/`model_actual`,
`system_fingerprint`, `service_tier`, `tool_calls` (names only —
`function.arguments`/tool `args` are never captured, since they can carry
unredacted caller-supplied content), `conversation_length`, and a
previously-nonexistent error path for the OpenAI wrapper (`error_taxonomy`
= `type(exception).__name__`, a real provider-native taxonomy; LangChain's
`on_llm_error` already existed). Neither integration had any test coverage
before this — both now do (`tests/unit/test_openai_integrity.py`,
`tests/unit/test_langchain_callback.py`, 13 new tests).

**Real behavior change**: both integrations' `redact_phi` constructor
parameter defaults to `True`. Callers may disable it only for controlled local
fixtures. The lower-level SDK façade applies its own `PrivacyPolicy` before
envelope hashing and persistence.
Full writeup: [Telemetry Ingestion Pipeline](../concepts/telemetry-ingestion.md).

## PHI/PII redaction

`security/redactor.py` — targeted, client-side masking (SSNs, emails,
phone numbers, credit cards, API keys/private keys, passwords, cookies,
recovery phrases, and medical record numbers). The OpenAI and LangChain
integrations call it before span attributes are set and default to
`redact_phi=True`. `telemetry/tracing.py`'s `trace_run`/`traceable` API and
the `PrivacyPolicy` façade boundary also redact before queueing or local
persistence.

**Real gap closed 2026-07-11**: the SDK's own documented, *recommended*
general-purpose tracing API — `telemetry/tracing.py`'s `trace_run`/
`traceable`/`client.traceable(...)` — captured a wrapped function's raw
arguments and return value with **no redaction at all**, contradicting
[Observability & PHI Safety](../concepts/observability-vtl.md)'s prior claim
that redaction was "wired into both instrumentation paths" (that page only
ever covered the two *integrations* above, not this lower-level, more
general API). Any consumer decorating their own LLM-calling function with
`@client.traceable(...)` was forwarding raw, unredacted prompt/completion
content toward the oracle. Fixed: a new `_redact_value` helper recursively
applies `redact_text` to every string leaf in `TraceRun.set_outputs`'s
value and `_capture_inputs`'s captured arguments, however deeply nested in
dicts/lists. See [Observability & PHI Safety](../concepts/observability-vtl.md)
for the still-open half (oracle-side defense in depth, LLM-as-judge — both
`[PLANNED]`).

## Also

- `bcc.py` — signed [BCC commitment](../concepts/bcc.md) construction, including
  chain/deployment binding and an optional canonical `invocation_id`.
- `posttool_report.py` — emits append-only post-tool effect reports correlated by
  `invocation_id`; it does not mutate the original intent or prove the external effect.
- No ZK prover ships in the SDK today (`prover.py` was removed with the
  proving pipeline; ZKP implementation being revisited — see
  [ZKP current status](../concepts/zkp.md)). `chain.set_zk_identity_commitment`
  routes the registry's one-time identity pin through `SovereignAgent.execute`.
- `security/attestation.py` — real AWS Nitro attestation *verification* (gen
  needs enclave hardware — honest, documented gap).

The package has unit and real-anvil integration coverage, plus opt-in Oracle E2E
tests (`ORACLE_E2E=1`) for real registration POST paths. Counts are intentionally
not frozen here because they drift; current results belong in test artifacts/logs.

Related: [Telemetry Ingestion Pipeline](../concepts/telemetry-ingestion.md),
[agent primitives](../concepts/agent-primitives.md),
[BCC](../concepts/bcc.md), [AIS](../concepts/ais.md),
[integrity-cli](integrity-cli.md), [AIS API — Versioned Wire Spec](../concepts/ais-api-spec.md).

## ERC-8004 public passport bridge

`integrity_sdk/erc8004.py` builds Tier-3 passport documents (DID backlink +
CAIP-10 registrations), resolves the confined `SovereignAgent` actor for
`agentWallet`, and links/unlinks the verified Oracle projection
(`POST/GET /v1/agent/{did}/erc8004`). See [identity tiers](../concepts/identity-tiers.md);
the native-conformance gap is tracked in PRODUCTION_GAPS §28, not hidden.

## Shared Billing Gateway (`billing/`, added 2026-11-13)

`integrity_sdk.billing` (`stripe_gateway.py`, `ledger.py`) defines the canonical, cross-ecosystem Stripe integration primitives shared between Xibalba Shield and Super-Cortex:

- `StripeGateway`: unified wrapper over the Stripe API pinned strictly to API version `2025-06-30.basil`. Standardizes checkout session creation, customer portal URLs, webhook event signature verification (`stripe.Webhook.construct_event`), and customer ID resolution.
- `MeterEvent` & usage helpers: shared metering structures for reporting usage events and overage calculation against tenant plans.
- Tenant lifecycle consistency: ensures both products share the same Stripe credentials, webhook secret validation, trial models, and cycle renewal calculation.

## MCP server deprecation (removed in `e1bf9ff3`)

The experimental standalone `mcp_server.py` was removed in commit `e1bf9ff3`. Exposing cryptographic signing and intent gating through a separate JSON-RPC server process introduced process lifecycle fragility and configuration hazards across local agent harnesses.

Current integrations instead use:
- `IntegrityAgent.open(agent_slug=..., harness=...)` via `agent_runtime.py` for direct in-process SDK binding.
- Native pre-tool hooks and hook runners (`integrity_sdk.hook_runner`) for in-process (unbenchmarked), fail-closed policy enforcement.

Harness configs (`settings.json`, Claude/Codex profiles) must not declare an `integrity` MCP server entry.

## Harness-neutral runtime (`agent_runtime.py`, added 2026-09-14)

`IntegrityAgent.open(agent_slug=..., harness=...)` is the shared runtime façade
for Hermes, Claude, Codex, Antigravity, OpenClaw adapters, and Shield. The SDK
owns stable slug-to-DID loading, key continuity checks, optional strict Oracle
registration checks, Shield's required device binding, and standard lifecycle
events (`session_started`, `model_call`, `tool_call`, `tool_result`, and
`session_completed`). Harness integrations only translate their native hooks
into `IntegrityAgent.emit()` calls.

Each logical agent must use a distinct slug and therefore a distinct keypair
under the canonical SDK DID store. A missing identity may be created for
provisioning, but a mismatched or missing file in an existing identity fails
closed. `require_registered=True` makes Oracle registration a startup gate;
unknown registration state is never treated as success. `device_id` is
optional for ordinary agents and required when `require_device_binding=True`.

When a harness profile root is supplied or discovered from its environment,
the runtime binds that profile to one agent DID in a **public** DID file,
`<root>/agent.did.json` (DID, public key, agent label, harness, root — no key
material). The private key never lives in the harness root: it is kept at
`$INTEGRITY_DID_HOME` (default `~/.integrity/did`) under
`profiles/<sha256(root)[:32]>/<agent>/`, mode 0600 in a 0700 directory, and a
key store configured inside the root is rejected. The root comes from the
explicit argument, `$INTEGRITY_PROFILE_ROOT`, or `HERMES_HOME`/`CODEX_HOME`/
`CLAUDE_CONFIG_DIR` — which must agree; two different roots fail closed rather
than being resolved by precedence. Keys written by earlier builds to
`<root>/.integrity/did/<agent>/` are relocated on first use (copy, verify the
same DID, then delete the in-root copy; a conflicting external key fails closed
and leaves the legacy key untouched), and the legacy `.integrity/identity.json`
binding is replaced by the DID file. Conflicting slugs, DIDs, profile roots, a
DID file whose DID does not derive from its public key, or one copied from
another root all fail closed. BCC nonce allocation is persisted under the identity store
and protected by a file lock so concurrent hook processes share a monotonic
counter. Cross-system adapters also preserve canonical invocation/session
identifiers and propagate identity attribution to Cortex and telemetry.

The 2026-09-14 local attribution canary opened each configured harness identity
and emitted `session_started` plus `model_call` lifecycle events. The batch
records preserved the expected DID and harness for Xibalba, Quant, Shield,
Codex, Claude, and Antigravity, with six distinct DIDs. This is local SDK
identity evidence; Codex, Claude, and Antigravity still require independent
on-chain registration before their strict live canaries can be claimed.

## One-line SDK façade and canonical identity registry

The developer-facing façade keeps basic integration to one line:

```python
from integrity_sdk import integrity
agent = integrity.auto()
```

`integrity.auto()` selects `INTEGRITY_AGENT_ID` and `INTEGRITY_HARNESS` when
set, otherwise uses the local defaults, loads the existing DID/key material,
and opens a redacted local telemetry boundary. Explicit configuration is:

```python
agent = integrity.init(
    agent_id="my-agent", harness="custom-openai-compatible",
    memory="required", telemetry="sqlite", identity="persistent",
)
```

`SDKAgent.session(...)` records session boundaries, while `prompt`, `response`,
`model_request`, `token_usage`, `tool_call`, `tool_result`, and
`memory_event` construct typed envelope events. The façade does not replace
the signed Oracle telemetry grammar; it creates the developer event boundary
that can be exported explicitly to Cortex, HTTP, OTLP/HTTP, or MCP.

The DID directory (`INTEGRITY_DID_HOME`, default `~/.integrity/did`) remains
the authority for key continuity and DID identity. The append-only
`identity_registry.jsonl` journal records non-secret runtime observations:
agent slug, harness, DID, principal, device, wallet references, DID-derived
controller, key fingerprint, registration status, timestamps, and provenance.
`identity_history()` and `latest_identity()` read that projection. A mismatch,
missing private key, or expected-DID conflict fails closed. The supported
`migrate_identity_store(...)` operation copies an existing identity and its
matching registry history without overwriting a conflicting destination or
regenerating keys.

## Universal telemetry envelope, transports, and delivery

`TelemetryEnvelope` is schema version 1 and includes event ID/type, agent/DID,
harness, principal, device, session/invocation/trace relationships, wall and
monotonic timestamps, payload and developer metadata, privacy state, content
hash, and payload hash. Event IDs are the idempotency keys. Unknown event types
are rejected at construction.

`LocalEventStore` supports append-only JSONL and SQLite. SQLite additionally
stores delivery attempts and can enforce `PrivacyPolicy(retention_days=...)`;
JSONL rejects retention configuration because an append-only file cannot
honestly erase expired bytes. `HttpTelemetryTransport`, `OTLPHttpTransport`,
`MCPTelemetryTransport`, and `CortexTransport` expose explicit destination
boundaries. HTTP, OTLP/HTTP, and Cortex retry transient failures with finite
exponential backoff. Delivery receipts distinguish failed, retrying,
acknowledged, and dead-lettered attempts; local acceptance is not canonical
remote indexing.

## Privacy policy and retention

`PrivacyPolicy` defaults to `mode="redacted"`, removes location unless
`allow_location=True`, and applies before envelope hashes and local writes.
`mode="metadata_only"` withholds content fields, while `mode="hash_only"`
retains deterministic SHA-256 and length metadata. Content is bounded by
`max_content_chars`. The redactor covers private keys, API/Bearer tokens,
passwords, cookies, cloud/database/SMTP credentials, recovery phrases, SSNs,
cards, emails, phones, and MRN markers. This is a heuristic protection layer,
not a legal de-identification guarantee; destination backstops remain
authoritative.

## Persistent Memory Bridge (`memory.py`, added 2026-07-30)

`memory.py` introduces a primitive-level persistent memory architecture based on the `TrustVault` class and a `MemoryBackend` adapter pattern (strategy pattern).
Instead of treating memory sync as an ad-hoc cron job, agents use the SDK to explicitly commit and cryptographically anchor their state to the `StateAnchor` primitive at the end of a session.

**MemoryBackends**:
- `JSONLBackend`: The default backend (append-only log).
- `RAGBackend`: [Stub] For vector databases.
- `GraphBackend`: [Stub] For relational graph memory.

**Pre-Flight Verification**:
When `vault.session(platform=...)` begins, the SDK invokes `verify_preflight()`. This queries the `integrity-oracle` for the agent's `StateAnchor` address, reads the `currentRoot()` directly from the EVM (via `web3.py`), and compares it against the local backend's derived `state_root`. If they mismatch, the session panics, protecting the agent from acting on tampered or out-of-sync local memory.

## `evidence_anchor.py`, added 2026-10-05 (B4)

Connector-only module anchoring `core.receipt_queue.ReceiptQueue` checkpoints to the
dedicated protocol evidence `StateAnchor` (see [contracts](contracts.md)'s
`DeployProtocolEvidenceAnchor.s.sol` and [bcc_middleware](bcc_middleware.md)'s matching
change). Unlike `chain.py`'s per-agent `anchor_vault_root`/`anchor_genesis_root`, this
anchors with a direct signed EOA call — this contract's admin is the protocol
operator's own key, not a `SovereignAgent`, so there is no `execute()` routing to do.
`anchor_pending_receipts(queue, ...)` is "queued receipts anchor after recovery": it
drives `ReceiptQueue.submit`, whose own durable `submitted_hashes` tracking means a
failed anchor call (this function raises) leaves every receipt in the batch still
pending for the next attempt, while a successful one is acknowledged and never
re-submitted. `tests/test_evidence_anchor.py` (3/3) runs the real
`DeployProtocolEvidenceAnchor.s.sol` script against the shared `deployed_chain` anvil
fixture — not a mock.

## `hook_runner.py`: harness PreToolUse gate client (B3; Shield gate added 2026-10-06, B2)

Connector module run out-of-process as `python -m integrity_sdk.hook_runner` from a harness's
hook configuration (installed by [integrity-cli](integrity-cli.md)'s `hooks install`). It never
runs inside `core`, and importing it loads no connector library (`requests` stays lazy).

`--gate bcc` signs a BCC commitment and POSTs it to `bcc_middleware`. **`--gate shield`** asks
`xibalba-shield`'s `shield gate-daemon` over a Unix socket (`docs/INTERFACE_CONTRACT.md` 15.5):
`query_shield_gate` sends one v1 JSON request and reads one v1 response. The request carries the
agent's **DID** and a JCS SHA-256 digest of the tool input (`tool_input_digest`) — **never the
input itself**, the same rule the BCC path follows. The socket path rule
(`default_shield_socket_path`: `XIBALBA_SHIELD_GATE_SOCKET`, else `$XDG_RUNTIME_DIR`, else
`~/.xibalba-shield`) is a deliberate copy of Shield's own because the SDK must not import
Shield; both repositories pin the same three cases in tests.

**Fail-open, and now actually loud.** If the daemon is missing, refusing connections, slower than
5 s, or answers incoherently (bad JSON, wrong `v`, a `decision` that is not `allow`/`deny`,
over 64 KiB), the call proceeds with `checked: false` — never read as an authorized allow. The
module always documented that this is "logged to stderr, never silently swallowed", but `main()`
only logged *exceptions*: an unreachable gate allowed the call with no trace, on the BCC path as
well. `main()` now writes `integrity hook_runner: <gate> gate UNCHECKED, allowing <tool>: <why>`
for both gates. Consequently an installed `--gate shield` hook with no daemon behind it enforces
nothing, which is why `hooks install` reports whether one is listening.

A deny is surfaced in Claude Code's `hookSpecificOutput` shape, with the daemon's `reason`. The
response's `rule_id`, `policy_hash`, `action` and `enforced` are passed through so a caller can
record *which policy* ruled and what an observe-mode daemon would have enforced.

**Verified against the real daemon, not only a test double.** `tests/unit/test_hook_runner.py`
runs the client against a stand-in speaking the documented v1 format (it is a double for the
*other repository's* end of a wire contract, labelled as such). Separately, the real
`integrity hooks install --gate shield`, the real runner, and the real `shield gate-daemon` over
real OPA and a signed pack were driven end to end: a registered agent was allowed, an
unregistered agent was denied by Shield's genuine Rego rule, the daemon's log held digests and none
of the command, and with the daemon stopped the hook failed open with a stderr line.

`[PLANNED]`: signed, chained per-decision receipts, and BCC/Shield conformance over a shared
compiled pack (the rest of `docs/EXECUTION_PLAN.md` B2).

## OPA refusals carry OPA's own compiler errors (2026-10-24)

`OpaClient.install` raises `OpaError("OPA_HTTP_ERROR", ...)` when OPA answers but refuses. The
message now includes OPA's **response body** -- its `code`, `message`, and one line per compiler
error with the offending file and row -- instead of only `HTTPError.reason`, which is just the HTTP
status phrase.

This was found the hard way: a Shield sensor crash-looped with
`OPA returned 400: Bad Request`, indistinguishable from a malformed request, and the cause had to
be reproduced by hand against a scratch OPA server. The body said
`rego_type_error: multiple default rules data.shield.policy.allow found at <checkout>/smb.rego:5,
integrity-pack/smb.rego:5` -- a module declaring the pack's package had been preloaded into the
shared OPA outside this client's `integrity-pack/` prefix, where `install` can neither own nor
remove it. See §2 of `docs/INTERFACE_CONTRACT.md` for that boundary rule.

`tests/unit/test_core_opa.py::test_a_refusal_carries_opas_own_compiler_errors` reproduces the
collision against a real OPA server and asserts the conflicting rule and both module ids reach
the message; a companion test covers the fallbacks (empty body, non-JSON body, a bare JSON
string, and a body longer than the 2000-character cap). Verified as a positive control: with the
body-reading call reverted, that test fails with the exact string the operator saw.

## Shared decision-contract vectors (B2 stage 4, 2026-10-11)

`tests/conformance/decision_vectors.json` states how a policy result is interpreted under the decision contract (C3):
63 hand-written vectors, run by the SDK through `resolve()` (`tests/unit/test_core_decision_vectors.py`), by BCC through
`PackPolicy.decide_sync`, and by Shield through its engine, so the gates cannot drift apart. Changing a vector is a
change to the contract surface. See `docs/design/bcc-shared-pack-migration.md`.

## Ontology hook projections (2026-12-14, opt-in extra)

`integrity-sdk[ontology]` adds `integrity_sdk/ontology.py` over the shared
`xibalba-ontology` v0.2.0 package: a pre-tool hook payload becomes an `xb:ActionProposal`
graph (hashes only — the bounded-telemetry rule; raw args never enter the graph) that
`guard_tool_call` validates against the closed shape, raising the one
`GuardrailViolation` type as the harness bridge's deny signal. Post-tool,
`lineage_graph_from_hook` emits a PROV-O activity→proposal→result graph as plain
`prov:Activity` — deliberately not `xb:Span`, because no signature exists hook-side and
the graph must not claim one. `IntegrityHookAdapter(ontology_tenant_id=…, lineage_sink=…)`
wires both in; without them the adapter is unchanged. Imports stay lazy: the
dependency-light core contract (`tests/unit/test_import_hygiene.py`) still passes with
rdflib/pyshacl absent from every core import. Tool→action-class defaults mirror (not
replace) bcc_middleware's authoritative `intent_type` map; unlisted tools classify as
`execute`. Verified: `tests/test_ontology.py`.

## Binding an actor to an existing record (2026-12-25)

`registration_onchain.bind_actor_to_existing_record` upgrades an existence-only
`AgentRegistry` record in place: `register` is first-write-wins, so a plain
`--onchain` record (`actor = 0`) could never gain a `SovereignAgent` by re-running
registration — the rerun just synced and reported `already_registered`. The upgrade
is guardian-only `setActor` with EIP-1271 actor consent (the guardian signs
`bindActorDigest`; `SovereignAgent.isValidSignature` delegates to its controller), an
optional preflighted `setDomain`, and no Oracle attestation round-trip. All refusals
(not registered/retired, guardian mismatch, codeless/ungoverned actor, verifier owner
mismatch, actor bound elsewhere, unjoinable domain, undeclared replace) are read-only
preflights that raise `ValueError` before any transaction. `register_onchain` with
`confined=True` on an actor-less record now takes this path (`outcome="actor_bound"`:
deploy, bind, sync); `integrity handle`'s no-actor refusal points at the same command.
Verified: `tests/test_registration_onchain_anvil.py` (upgrade, direct bind +
idempotency, non-guardian/replace refusals) against the real Deploy.s.sol registry.

## Ontology v0.8.0 migration (2026-12-28)

`integrity-sdk[ontology]`, `bcc_middleware`, and `integrity-oracle/python`
pin `xibalba-ontology` to tag `v0.8.0` (`abc96056`). Removed v0.7 terms
(`xb:did`, `xb:withinTenant`, `xb:controls`, `xb:accountOf`,
`xb:ownedByOperator`, `xb:Operator`, bare state individuals,
`xb:SubjectId`, `xb:LegacyKeyId`, `xb:MemoryDocument`) have no emission sites
left in integrity-core: DID identity is `currentDid` + `xb:Identity`
(`identityDid`, `DidClassSubject`/`DidClassKey`), tenancy is
`xb:FleetMembership` (`memberOf`, `RegistrationStateRegistered`), and anchor
states are `AnchorStateAnchored/Pending/Failed`. `erc8004_binding_graph`
now delegates to the canonical `erc8004_to_graph` (legacy Oracle/API field
and binding-state aliases normalised in the wrapper; public function and
`Erc8004BindingInvalid` unchanged). `agent_registration_graph` emits
`FleetMembership` when a tenant is given; the v0.8 registration shape itself
no longer asserts a tenant edge. `SubjectIdError` /
`is_subject` in `integrity_sdk/identity/` are internal SDK API (no ontology
emission) and are kept. Verified: `integrity-sdk/tests/test_ontology.py`,
`bcc_middleware/tests/test_ontology_gate.py`,
`integrity-oracle/python/tests/test_ontology_guard.py` against the tagged
package locally (the ontology namespace has no deployed endpoint; see the
ontology repo's `docs/ontology/NAMESPACE.md`).
