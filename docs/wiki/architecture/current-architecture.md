---
title: Current Architecture (code-verified at HEAD)
created: 2026-12-13
updated: 2026-12-13
type: architecture
tags: [architecture, control-layer, ais, bcc, identity]
confidence: high
source_files:
  - docker-compose.yml
  - integrity-oracle/backend/src/routes.rs
  - bcc_middleware/app/main.py
  - integrity-sdk/integrity_sdk/did.py
  - integrity-cli/integrity_cli/main.py
  - contracts/script/Deploy.s.sol
  - STATUS.md
---

# Current Architecture (code-verified at HEAD `570e79b`)

This page describes what the code in this repository actually is today, verified
against source — not the aspirational design. Readiness boundary: **strong
testnet prototype, not production-ready** (see `STATUS.md`). Related:
[ecosystem dependencies](ecosystem-dependencies.md), [AIS](../concepts/ais.md),
[BCC](../concepts/bcc.md), [DID](../concepts/did.md).

## Table of contents

- [Components](#components)
- [How a governed action flows](#how-a-governed-action-flows)
- [Identity: two generations](#identity-two-generations)
- [Defaults are observe-only](#defaults-are-observe-only)
- [Known divergences and gaps](#known-divergences-and-gaps)
- [Removed architecture](#removed-architecture)

## Components

| Component | Stack | Role |
|---|---|---|
| `integrity-sdk/` | Python ≥3.12 library (no console script) | Agent identity, BCC commitments, telemetry, packs/receipts (`core/`), hooks runner, local AIS |
| `integrity-cli/` | Python/Typer, entrypoint `integrity` | Operator CLI: `init`, `register`, `identity`, `hooks`, `gate`, `receipts verify`, `handle`, `policy`, `tenant`, `erc8004` |
| `integrity-oracle/backend/` + `scoring-core/` | Rust/Axum + Postgres/Timescale + Redis | **Canonical, deployed** oracle (Google Cloud): registration directory, signed telemetry ingest, authoritative AIS (`scoring-core` crate), XNS directory, verification tiers, OTLP/gRPC receiver (unsigned, never feeds AIS). Never writes chain |
| `integrity-oracle/python/` | FastAPI port | Parallel Python port held to a **parity requirement** against the canonical Rust oracle; subject routes ported to Rust 2026-12-13; 57/64 Rust routes present at canonical paths, 7 documented missing in Python (route-parity test locks the list); handler-level behavior parity not yet achieved — not the deployed service |
| `bcc_middleware/` | FastAPI + OPA/Rego or signed-pack WASM | Pre-execution gate `POST /v1/bcc/intercept`; receipts, Merkle batching → `ActionAnchor`, AIS checkpoint loop → `AISRegistry` |
| `contracts/` | Solidity 0.8.28 / Foundry, 52 `.sol` files | Shared singletons (`AgentRegistry`, `StakeVault`, `AISRegistry`, `ActionAnchor`, `PolicyRegistry`, `TrustConfig`), `SovereignAgent` + wallet stack (`IntegrityHook`/`IntegrityGuard`), health vertical, legacy oracle contracts (`StateAnchor`, `ReputationRegistry`, `RejectAllZkVerifier`) |
| `packs/` | `integrity.pack/1` Rego packs | `base`, `bcc`, `hipaa` — all unsigned in-repo; base/hipaa are one-rule stubs, bcc is the full decision-contract port |
| Compose stack | Postgres/Timescale :5436, Redis :6379, OPA :8181, oracle :8080 + OTLP :4317, BCC :8000 | Loopback-bound; shield service builds from sibling repo |

There is **no frontend, dashboard, or userapi code** in this repo (extracted to
`integrity-console`), no ZK circuits or prover (ZKP implementation being
revisited; verifier interfaces remain in `contracts/src/oracle/`, testnet
verifier placeholder — see [ZKP current status](../concepts/zkp.md)), and no
governance/market/CCIP contracts.

## How a governed action flows

1. Agent (SDK or Claude Code hook) builds a signed BCC commitment — only the
   hash of the intent payload crosses the wire.
2. `bcc_middleware` verifies signature, nonce (in-memory), freshness,
   quarantine, then policy (default `policies/bcc.rego` on OPA; signed-pack and
   WASM modes optional). Policy/BAA failures deny; see defaults below.
3. Decision optionally written as a signed, hash-chained
   `integrity.receipt/1` (off unless configured), verifiable offline via SDK
   or `integrity receipts verify`.
4. Approved commitments batch into a Merkle root anchored best-effort to
   `ActionAnchor`; authorization is never reversed on anchor failure.
5. Signed telemetry (`POST /v1/telemetry/ingest`) is re-derived server-side;
   Rust `scoring-core` computes AIS (weighted geometric mean, tier ceilings
   300/600/850/1000; ZK boost is dead code, always 1.0).
6. bcc_middleware's scoring loop posts AIS checkpoints to `AISRegistry` for
   actor-bound agents only. Off-chain-only agents get no on-chain score.

## Identity: two generations

- **Legacy key-DID:** `did:integrity:<sha256(pubkey)>`, gasless off-chain
  registration (`POST /v1/agent/register/offchain`, tier 1), optional on-chain
  `AgentRegistry` binding and ERC-8004 passport. Verification tiers 2/3
  (DNS/GitHub, TEE/KYC) are implemented in the Rust oracle and raise the AIS
  ceiling; policy never requires above tier 1 today.
- **v2 subject identity:** `integrity init` creates four role keys
  (subject/auth/telemetry/device) in `agent.did.json` v2. Registration
  routes (`POST /v1/subject/challenge|register`, `GET /v1/subject/{subject}`,
  `POST …/rotate`) are implemented in both oracles as of 2026-12-13
  (ported to canonical Rust; Python-SDK-signed envelope vector verified;
  Rust DB paths not yet smoke-tested against live Postgres).
- XNS directory handle claims require a signed proof of possession
  (`integrity.xns.claim.v1`, domain-separated canonical JSON binding DID,
  handle, key, timestamp; ±300s freshness) verified identically in both
  oracles before any DB write; CLI/SDK sign with the agent key and refuse
  DIDs the key does not control. Fixed 2026-12-13 with rejection tests in
  both oracles (unauthenticated/wrong-signer/stale/different-handle).

## Defaults are observe-only

Out of the box: BCC shadow mode **on**, signed pack **off**, receipts **off**,
AIS-zone gate **off**, receipt anchoring **off**, Claude Code hook layer
**fails open** and gates only `Bash|Write|Edit|MultiEdit|NotebookEdit` (not
read/MCP tools). The policy engine fails closed; the default deployment does
not enforce. Enforcement is an operator configuration choice, per pilot.

## Known divergences and gaps

- Committed `deployments.baseSepolia.json` lacks all v3 singletons; on-chain
  registration/AIS checkpoints/BCC anchoring no-op as shipped until redeployed
  via `contracts/script/Deploy.s.sol`.
- Rust vs Python oracle divergence: the Rust oracle is canonical and
  deployed (Google Cloud); the Python port is under a parity requirement
  subject registration now identical; Python still lacks 7 routes
  (github/tee/kyc/revoke challenges, audit/anchor — locked in
  `python/tests/test_route_parity.py`) and handler-level behavior differs
  (shallow Python handlers, shield token scheme, KYC strength, ed448), so
  full parity is not yet demonstrated.
- Middleware security state (nonce replay, circuit breaker, token budget) is
  in-memory; restart/replicas reset it.
- Hook AOS fields fixed 2026-12-13: SDK resolves AOS context before signing
  into canonical signed `intent_rationale` (`agent_thought` is an
  equal-valued alias only); the Claude Code hook supplies real trace/span IDs
  and a truthful declared rationale. Verified end-to-end: hook commitment
  accepted by the real OPA AOS gate via `POST /v1/bcc/intercept`.
- Oracle does not anchor telemetry roots (`merkle_root_id` always null).
- Personal Care Agency OS is a private pilot (pack id
  `nurse-rachel-wi-medicaid` in Shield); no public repo.

## Removed architecture

Cut to `integrity-lab` or deleted. Their wiki pages were moved out of
`docs/wiki/` on 2026-12-13 into `docs/archive/2026-12/wiki/` (concepts:
governance, integrity-market, former ZKP pipeline; entities: integrity-zkp,
integrity-dashboard, integrity-userapi) and are historical record only:
on-chain governance, prediction/binary markets + `A2ACapitalPool`, CCIP
cross-chain bridge, Noir ZK proving pipeline (ZKP implementation being
revisited; `IZkVerifier` / `VerifierRegistry` / `RejectAllZkVerifier`
interfaces remain in code, testnet verifier placeholder), legacy 7-clone
PrimitiveSet registration, dashboard/userapi (now `integrity-console`).
