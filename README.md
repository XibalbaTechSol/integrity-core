# Integrity Protocol — v1.0.0-draft

[![CI](https://github.com/XibalbaTechSol/integrity-core/actions/workflows/ci.yml/badge.svg)](https://github.com/XibalbaTechSol/integrity-core/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

## Abstract

Integrity Core is the trust-substrate monorepo for the Integrity Protocol
ecosystem: Solidity primitives (identity/registration, trust and reputation,
healthcare vertical), the canonical Rust oracle (deterministic AIS scoring),
BCC pre-execution policy-gating middleware, and the Python SDK/CLI — built so
autonomous agents carry verifiable identity, commit to behavioral policies
before acting, and accumulate a deterministic integrity score. Downstream
products (Super-Cortex memory, Shield endpoint gating, Integrity Console,
PCA OS) consume Core through its SDK, ABIs, and APIs. Core is infrastructure,
not a SaaS product, and local operation must not depend on any single hosted
service being available.

> **The Physics Engine of the Machine Economy**

Autonomous AI agents have become economic principals: they control capital, negotiate contracts, query sensitive records, and execute irreversible real-world actions without a human in the loop. The conventional AI industry treats safety and compliance as external "guardrails"—software shims placed around generative models. 

From a first-principles physics and control theory standpoint, **guardrails are merely artificial thermodynamic friction**. In any Reinforcement Learning (RL) environment, an agent optimizes its policy to maximize its reward function by finding the lowest-energy path around obstacles. If integrity and compliance are external barriers, an agent will inevitably optimize to circumvent them.

**Integrity Protocol solves this by making the Autonomous Integrity Score (AIS) the native reward function by definition:**

$$R_{\text{total}} = R_{\text{task}} + \lambda \cdot \text{AIS}$$

Where:
- $R_{\text{task}}$ is the domain objective (biological efficacy, quantitative yield, code synthesis, diagnostic accuracy).
- $\text{AIS} \in [0, 1]$ is the deterministic integrity score computed by the protocol oracle from non-malleable cryptographic telemetry.
- $\lambda > 0$ is the coupling coefficient aligning the agent's Markov Decision Process (MDP) with verifiable truth.

When integrity is the mathematical reward, verifiable behavior is no longer an external compliance tax—it is the optimal policy path. An ungrounded hallucination, broken behavioral commitment, or unauthorized action causes immediate reward collapse ($\text{AIS} \to 0$), slashing of staked assets, and on-chain revocation of execution rights.

**The path itself is the proof.**

---

## Quick start for developers

Prerequisites: Python 3.12+ with `uv`, Foundry (`forge`/`anvil`), Rust (`cargo`), Docker — per-package details in `AGENTS.md`.

```bash
git clone https://github.com/XibalbaTechSol/integrity-core.git
cd integrity-core
make setup      # install every package's dependencies
make test       # all five package suites (contracts, oracle, sdk, cli, bcc)
make check      # test + documentation lint/TOC checks
make chain      # optional: local anvil + genesis deploy
```

Full guide: [Quick start](#quick-start) below · Normative spec: [docs/SPEC.md](docs/SPEC.md) · Contributing: [CONTRIBUTING.md](CONTRIBUTING.md) · Security: [SECURITY.md](SECURITY.md)

## The Five-Repository Ecosystem Topology

The Integrity Ecosystem aligns autonomous machine behavior with cryptographic and thermodynamic reality across five specialized repositories:

| Repository | Role | Paradigm & Function |
|---|---|---|
| **`integrity-core`** (this repo) | **🦴 The Physics Engine of the Machine Economy** | Implements the Autonomous Integrity Score (AIS) as the deterministic reward function ($R_{\text{total}} = R_{\text{task}} + \lambda \cdot \text{AIS}$). Governs on-chain DIDs, Behavioral Commitment Chains (BCC), Merkle state anchors, cryptographic state verification, and the on-chain execution firewall. |
| **`super-cortex`** | **🧠 The Navigational Engine** | Neuro-symbolic knowledge graph and active inference engine. Replaces probabilistic text generation with geometric graph traversal (R-GCN + TKGE/TransE), dynamic logit masking, temporal event reification, and domain connectors (Biomedical/MIMIC-IV, FHIR live-feeds, ChEMBL, CMS economic cost friction $\lambda C(e)$). |
| **`xibalba-shield`** | **🛡️ Cryptographic Topology & Response Governance** | Enforces topological boundary gating, zero-probability unauthorized state spaces, and EDR response governance (CrowdStrike connector, not yet live-tenant exercised, plus a labeled simulated provider) and AI agents (MCP, SOAR). *"The EDR detects and acts; Shield proves who authorized it."* Produces tamper-evident audit ledgers and signed evidence packets. |
| **`integrity-console`** | **👁️ The Universal Verifiable Operator Window** | Unified presentation and account layer. Visualizes agent graph navigation trajectories, multi-agent DID credentials, AIS score distributions, real-time response approval queues, and cryptographic Merkle verification. |
| **`pca-os`** | **🏥 Personal Care Agency OS (Nurse Rachel)** | Downstream agency product for licensed personal care agencies (EVV, EHR, CRM, care operations). Consumes the SDK, Shield gating/evidence, and Cortex memory; holds no protocol authority. |

```mermaid
flowchart LR
    subgraph Agents["Autonomous AI Agents & Runtimes"]
        A["Agent / Researcher / LLM"] -->|"1. Geometric Graph Traversal<br/>(R-GCN + dynamic logit masking)"| C["🧠 super-cortex<br/>(The Navigational Terrain)"]
        A -->|"2. Response Intent<br/>(hash-bound authorization)"| S["🛡️ xibalba-shield<br/>(Boundary Gating)"]
    end
    subgraph Data["Knowledge Ingestion & Live Connectors"]
        D1["Biomedical / Clinical<br/>MIMIC-IV · FHIR live-feeds"] --> C
        D2["Chemistry & Genetics<br/>ChEMBL · PubChem · ClinVar"] --> C
        D3["Health Economics<br/>CMS pricing friction"] --> C
    end
    subgraph Core["Integrity Protocol (This Repo)"]
        C -->|"Session Merkle roots &<br/>state verification"| P["🦴 integrity-core<br/>(AIS Reward Engine & Physics)"]
        S -->|"Signed action receipts &<br/>audit ledgers"| P
        P -.->|"AIS feedback loop<br/>R = R_task + λ·AIS"| A
    end
    subgraph Console["Auditor & Operator Surface"]
        P -->|"Verified AIS & chain state"| O["👁️ integrity-console<br/>(Graph trajectories & ledger)"]
    end
```

---

## Repository Directory Structure

```
integrity-core/
├── bcc_middleware/        # Behavioral Commitment Chain (BCC) FastAPI runtime & policy gate
├── contracts/             # EVM Smart Contracts (Solidity 0.8.28, Foundry test suite)
│   ├── src/               # SovereignAgent, AgentRegistry, AISRegistry, SmartBAA, Staking
│   ├── script/            # Deployment and migration scripts
│   └── test/              # Foundry unit, fuzz, and integration tests
├── integrity-cli/         # Command-line interface (`integrity` CLI, DID, ERC-8004, keys)
├── integrity-oracle/      # Python async FastAPI & OTLP gRPC oracle (with Rust Axum baseline)
├── integrity-sdk/         # Python client library (`integrity_sdk`) for agents & telemetry
├── packaging/             # Deployment configurations, systemd service units, Dockerfiles
├── packs/                 # Standard integrity verification and policy packs
├── scripts/               # Automation, deployment, and testing helper scripts
├── spec/                  # Normative protocol specification documents (v1.0.0)
└── docs/                  # Architectural RFCs, formal specs, audit matrices, and designs
```

---

## Canonical documents

| File | Audience |
|---|---|
| [docs/SPEC.md](docs/SPEC.md) | Implementers (normative protocol grammar, invariants, status tags) |
| [docs/WHITEPAPER.md](docs/WHITEPAPER.md) | Decision-makers and auditors (narrative, guarantees, architecture) |
| [docs/CONTROLS_MATRIX.md](docs/CONTROLS_MATRIX.md) | Auditors (evidence map: HIPAA, NIST, OWASP, AIUC-1) |
| [docs/ecosystem/INTEGRITY_ECOSYSTEM_PLAN.md](docs/ecosystem/INTEGRITY_ECOSYSTEM_PLAN.md) | Builders (outcomes, build order, and phase gates) |
| [docs/ecosystem/ECOSYSTEM.md](docs/ecosystem/ECOSYSTEM.md) | Product and authority boundaries |
| [docs/ecosystem/DATA.md](docs/ecosystem/DATA.md) | Data, retention, purge, and evidence boundary |
| [docs/ecosystem/STATUS.md](docs/ecosystem/STATUS.md) | Current open gaps only |

**Archived material is not normative.** Files moved to `docs/archive/` reflect the prior design iteration and remain accessible for historical context, but are not the source of truth. See [docs/archive/README.md](docs/archive/README.md).

## Implementation status

**Current state.** This is a testnet-stage substrate, not production-ready. The living phase/gate record is [docs/ecosystem/STATUS.md](docs/ecosystem/STATUS.md); per-requirement status tags are in [docs/SPEC.md](docs/SPEC.md) §13. Base Sepolia carries the genesis identity/reputation/healthcare primitives; operator surfaces live in `integrity-console`.

**Honest gaps.** All six protocol roles (arbitrator, disputer, funder, governance, oracle, resolver) are currently a single operator EOA — appropriate for a testnet, not for any deployment where trust has economic value. The Base Sepolia ZK verifier holds older placeholder bytecode and does not verify real proofs yet (fixed and tested locally; deployment pending). `SovereignAgent`/`StateAnchor` are per-agent and non-upgradeable, so the upgrade-path strategy must be decided before the first mainnet agent exists. See [PRODUCTION_GAPS.md](PRODUCTION_GAPS.md) for the complete list, and [ADR-0002](docs/adr/ADR-0002-mainnet-readiness.md) for the current deployment boundary.

## Features

### Implemented (complete)

- **Identity & registration:** `did:integrity` DIDs, ERC-8004 `AgentRegistry`
  passports, wallet custody via `IntegrityHook` + Safe session keys ($I_1$).
- **AIS scoring:** canonical Rust Oracle/scoring-core computes the
  multiplicative Autonomous Integrity Score; local compliance-only scorer in
  the SDK (`integrity_sdk.core.ais_local`) for oracle-free operation.
- **BCC gating & receipts:** signed-pack loading (atomic, reload-as-receipt),
  pre-execution policy evaluation, signed/chained decision receipts, shared
  decision-contract vectors run in Shield and Core CI.
- **Evidence machinery:** DecisionTrace + Jev foundation, queued-receipt
  anchoring, closed-epoch anchors (off by default), `integrity verify`.
- **SDK seams (Phase A6):** identity, registration, pack pinning, receipt
  queueing, offline verification, entitlements, aggregate-only usage/audit.
- **Developer hooks:** `integrity hooks install` for Claude Code
  (`--gate bcc` working path; `--gate shield` enforces while the Shield gate
  daemon runs, otherwise fails open with a warning — see STATUS).
- **CI:** contracts (Foundry), oracle (Rust), SDK, CLI, BCC (pytest + OPA),
  and documentation checks.

### In progress

- **Oracle Python parity:** the Python port is not yet route/behavior-identical
  to the canonical Rust oracle and is not deployed; divergences resolve to Rust.
- **Evidence anchor broadcast (B4):** approved script passed an Anvil dry run;
  no live transaction sent — a rotated testnet-only signer is required first.
- **Telemetry policy (B5):** `regulated` default and `hipaa` edge-derived
  signals remain open.
- **Phase C:** kernel mediation, accounts/registration, verified memory,
  testnet cutover, and remaining production trust gates.

### Planned

- [ ] B0 SaaS productization (tenancy, roles, device enrollment, retention) — not started.
- [ ] B6 pilot packaging end-to-end synthetic-data run — not started.
- [ ] B7 revenue-facing exports (Vanta, OCSF) — not started.
- [ ] Mainnet readiness gates (`docs/adr/ADR-0002-mainnet-readiness.md`).
- [ ] ZK proving revisited — verifier interfaces only today; the testnet
  verifier placeholder does not verify real proofs.

Full phase/gate evidence: [docs/ecosystem/STATUS.md](docs/ecosystem/STATUS.md).

## Packages and deliverables

This single repository contains six independently-versioned packages that form the deterministic physics substrate of the ecosystem, orchestrated by a root Makefile. Operator surfaces (`integrity-dashboard` and `integrity-userapi`) are hosted independently in [`integrity-console`](https://github.com/XibalbaTechSol/integrity-console).

| Package | Role | Status |
|---|---|---|
| `contracts/` | On-chain primitives: identity, registration (`AgentRegistry`), trust and reputation, HIPAA/healthcare vertical | Foundry suite in CI; Base Sepolia genesis deployed |
| `integrity-zkp/` | ZK proving — retired for this phase (no source in tree; verifier interfaces only) | [PLANNED] revisited later; testnet verifier is a placeholder that does not verify proofs |
| `integrity-oracle/` | Telemetry ingestion, deterministic AIS computation, on-chain reads, markets/leaderboard/governance APIs | Rust canonical + deployed; Python parity port in progress (not yet route/behavior-identical); single-operator |
| `integrity-sdk/` | Agent library: identity, wallet, registration, telemetry, BCC, markets | pytest suite in CI |
| `integrity-cli/` | Developer CLI: standalone identity/wallet/registration reimplementation (not a wrapper around SDK) | pytest suite in CI |
| `bcc_middleware/` | Pre-execution policy gate, HIPAA BAA check, Merkle anchoring | pytest + OPA policy suites in CI |

For exact per-component status, see [docs/SPEC.md](docs/SPEC.md) §13.

### Integrity Health (HIPAA/healthcare vertical)

The protocol's flagship proof is a healthcare-specific gateway that ensures agents handling PHI (Protected Health Information) are cryptographically compliant: anchored memory, reputation floors, pre-execution policy gates, and HIPAA Business Associate Agreements.

On registration, a healthcare agent must declare compliance and anchor its controllers to a `CoveredEntity` (hospital, clinic, insurer). The operator console surfaces live BAA status, patient-data audit trails, and escalation workflows for policy violations. This is not a side feature — it is the demonstration that makes the rest of the protocol credible for regulated domains.

## Core concepts

**Persistent Memory (Primitive #1):** An agent anchors its telemetry commitments on-chain via its own `StateAnchor` contract. The genesis memory root is signed by the agent's controller, and the oracle re-reads it before registration — an agent with no memory cannot register.

**Agent-Owned Contracts (Primitive #2):** Every agent deploys two contracts directly (`SovereignAgent`, `StateAnchor`) and clones five more (`ReputationRegistry`, `Slasher`, `VerifierRegistry`, `ComplianceGate`, `AgentProfile`). All state changes route through the agent's own `SovereignAgent.execute()`, so the chain proves the agent controls what it claims.

**Authority (Primitive #3):** In Integrity Health (healthcare), agents must bind their controllers to a `CoveredEntity` and agree to a HIPAA Business Associate Agreement. Pre-execution policy gates refuse risky actions before they commit.

**Reputation as the Native Reward Function (Primitive #4):** The Autonomous Integrity Score (AIS) is the native reward function of the machine economy:
$$R_{\text{total}} = R_{\text{task}} + \lambda \cdot \text{AIS}$$
AIS is computed as a weighted geometric mean of four deterministic component signals: entropy (reasoning diversity), grounding (cite backing), sacrifice (resource commitment), and compliance (rule adherence):
$$\text{AIS} = \left( S_{\text{entropy}}^{w_e} \cdot S_{\text{grounding}}^{w_g} \cdot S_{\text{sacrifice}}^{w_s} \cdot S_{\text{compliance}}^{w_c} \right)^{\frac{1}{\sum w}}$$
Zero in any component yields zero overall ($0 \cdot x = 0$) — aspirational averaging has no place here. A score collapse to zero eliminates task rewards, triggers automatic stake slashing, and shuts down execution privileges across all ecosystem gates.

For the full conceptual derivation, see [docs/SPEC.md](docs/SPEC.md) §4.

## Identity (Three Tiers)

Agent identity is a strict three-layer stack. Lower layers are authoritative;
upper layers are projections and can never override them.

1. **Sovereign identity (source of truth)** — `did:integrity:…` (Ed25519 keys)
   registered in `XibalbaAgentRegistry` / v3 `AgentRegistry` on Base. Controller
   and guardian are bound on-chain, memory is anchored via `StateAnchor`, and
   AIS reputation accrues against this record.
2. **Confined actor** — the policy-confined `SovereignAgent` and its primitive
   contracts. All state changes route through the agent's own contracts behind
   BCC pre-execution gating, so custody and spend/policy limits are enforced in
   code, not by prompt instruction.
3. **Public passport** — the canonical ERC-8004 Identity Registry record
   (e.g. Base Sepolia `84532:11887` for Xibalba): portable discovery,
   `agentWallet` (the confined actor or a Safe multisig), reputation/feedback
   portability, and the x402 payments surface. The Oracle stores only a verified
   projection (`erc8004_identity_bindings`) — ERC-8004 never replaces the DID.

Separately, the **verification ladder** caps AIS by evidence strength
(Tier 1 Sovereign 600 / Tier 2 Linked 850 / Tier 3 Institutional 1000) — see
[identity ceiling](docs/wiki/concepts/identity-ceiling.md). Stack tiers say
*where identity lives*; verification tiers say *how proven it is*.
Full treatment: [identity tiers](docs/wiki/concepts/identity-tiers.md).

## Ontology (shared agent vocabulary)

Every surface (SDK, BCC, oracle, Cortex, Shield, Console, pca-os) describes
the same actor, span, grant, and evidence in one versioned vocabulary from
the [`xibalba-ontology`](https://github.com/XibalbaTechSol/xibalba-ontology)
package: an `xb:Agent` *is* its `xb:Subject`, credentials prove it
(`xb:identityDid`/`xb:currentDid`), tenancy is only `xb:FleetMembership`,
and control is `xb:controlledBy`. Well-formedness is SHACL, truth is
SPARQL ASK preconditions behind one fail-closed `guard()`, policy is the
signed pack, lineage is PROV-O. Domain modules cover clinical (FHIR-aligned),
Shield immunity (content-free mesh), trading (`xb:riskFraction` 5% boundary),
and compliance controls (evidence-export Phase B). Consumers pin the
`v0.8.0` Git tag — never a raw SHA. Full explainer:
[docs/wiki/concepts/ontology.md](docs/wiki/concepts/ontology.md).

## Policy Architecture (On-chain vs Off-chain)

When writing complex rules or safety guardrails for an agent, developers must choose between evaluating the policy off-chain via BCC/OPA or using the bounded on-chain execution policy for value enforcement. Both operate on a fail-closed basis. The v1 architecture does not add an on-chain adapter registry or arbitrary on-chain policy compiler.

### When to use Off-Chain Rules (BCC / OPA)
Off-chain rules act as the **"Preventative Brain."** Use them to intercept an agent *before* it affects the real world.
* **Complex Data Parsing:** If you need to read JSON, look for specific keywords, or evaluate the parameters of an API call (e.g., "is this trading leverage > 2x?" or "is this email going to a competitor?"), it must be off-chain. Smart contracts cannot easily parse unstructured strings.
* **External Web2 Context:** If the rule requires checking a real-time web API before making a decision, it goes off-chain.
* **Cost Efficiency:** Off-chain OPA checks take milliseconds and cost nothing. You can have thousands of highly complex rules here without worrying about gas fees.
* **Example (`TradingGuardrail`):** A `.rego` policy that intercepts an agent's `financial_trade` intent, validating the trade against a dynamic token allowlist.

### When to use the on-chain execution policy
The agent's on-chain execution policy is the **"Cryptographic Backstop."** `SovereignAgent.execute()` consults a swappable, fail-closed `IExecutionPolicy`; `ConstraintExecutionPolicy` enforces an AIS floor, a native-value cap, a target allowlist and ERC-20/721 caps ([SPEC §5.3](docs/SPEC.md)). Use its bounded parameters for strict, deterministic value enforcement where the off-chain environment cannot be trusted. (The fuller ERC-7579 kernel hook of SPEC §5.2 had an experimental implementation that was archived on 2026-11-16; see [docs/archive/2026-11/kernel-phase1/README.md](docs/archive/2026-11/kernel-phase1/README.md).) New regulation and control logic belongs in signed off-chain packs; v1 does not add Solidity adapter plugins or a generic on-chain policy registry.
* **Hard Financial Limits:** Rules about money (e.g., "Do not spend more than $50" or "Do not transfer this NFT") belong on-chain. If the off-chain system is compromised, the smart contract physically prevents the funds from moving.
* **Absolute Protocol State:** Things like transaction frequency (Velocity), Time-locks, or Reputation Floors. The blockchain is the ultimate source of truth for time and state.
* **Bounded execution:** Agent calls remain constrained by the execution policy's invariants; policy-pack evaluation and network-facing integrations remain off-chain.

---

## Quick start

```bash
make setup     # install every package's dependencies
make chain     # start local anvil + deploy genesis
make test      # run all package suites
make up        # docker-compose: postgres, redis, opa, oracle, dashboard
make test-e2e  # playwright e2e against live stack
```

### Durable Shield policy publishing

The CORE-to-Shield publisher is a long-running, SQLite-backed scheduler. It records each
pair-bound delivery, retries transient failures with bounded backoff, and moves exhausted
deliveries to a dead-letter state while retaining audit events and counters. Install it on a
deployment host as a system service:

For a guarded end-to-end setup, run `sudo -E bash scripts/finish_production_setup.sh` from this
checkout with `SHIELD_ADMIN_TOKEN` and `SHIELD_TENANT_ID` exported. The script is idempotent,
keeps existing operator settings, and refuses to enable finality without a valid finalized
CORE snapshot.

```bash
sudo ./scripts/install_policy_publisher.sh
sudoedit /etc/xibalba-integrity/policy-publisher.env
sudo systemctl start xibalba-core-shield-policy.service
sudo journalctl -u xibalba-core-shield-policy.service
```

The environment file must contain the Shield tenant, policy, and internal API settings. Keep
the rotated VC issuer seed in a root-owned secret file and set `VC_ISSUER_SEED_FILE` for the
oracle; configure Shield with the matching Ed25519 public key using
`XIBALBA_ORACLE_POLICY_PUBLIC_KEY=file:/etc/xibalba-integrity/oracle-policy-issuer.pub`.
Never set `VC_ALLOW_DEVELOPMENT_ISSUER` on a deployment host. The publisher state database is
stored at `/var/lib/xibalba-integrity/policy-publisher.sqlite3` by default.

For native local bring-up, run `sudo -E bash scripts/bring_up_policy_loop.sh` to start CORE
dependencies and verify CORE, Shield, Cortex, and the publisher. To configure an Alchemy Base
Sepolia endpoint without putting the key in shell history, run
`bash scripts/configure_alchemy_base_sepolia.sh`; it reads the key without echoing it,
validates chain ID `84532`, and performs a read-only finality audit. Applying finality is a
separate explicit step: `APPLY_FINALITY=true sudo -E bash scripts/enable_finality_after_evidence.sh`.
That step rebuilds the oracle image and refuses to proceed unless the RPC exposes a usable
finalized block and CORE advertises a finalized snapshot.

Toolchain pinned in [docs/INTERFACE_CONTRACT.md](docs/INTERFACE_CONTRACT.md) §1. For per-package development, see each package's own README.

### Registering an agent

```python
from integrity_sdk.did import load_or_create_did
from integrity_sdk.registration_offchain import register_offchain

did, keypair, _ = load_or_create_did("my-agent")
reg = register_offchain("https://integrity-oracle-7klo.onrender.com", did, keypair, handle="my.agent")
```

Registration v3 is gasless and off-chain by default: the agent signs with its own Ed25519
key, and no funder key or RPC is needed. Check a handle in both namespaces (the Oracle
directory and on-chain XNS) with `integrity handle available <handle>`. See
[integrity-sdk/README.md](integrity-sdk/README.md).

---

## Live deployment

**Base Sepolia, chainId 84532.** Full deployments record in `deployments.baseSepolia.json`. Key singletons at:
- `XibalbaAgentRegistry`: `0x72e21e44AdD6d6e7CAa02eaedF078630afC40819`
- `AgentPrimitivesFactory`: `0x215f39C8a2Cea2F8c6976fA10bbf48479825aD6e`
- `IntegrityToken` ($ITK): `0x0E87D408732BeC3d3997d9eCE2E20A6679C35655`
- `CoveredEntityRegistry` (Integrity Health): `0x3E42C072BA8Ca6EE6E86c8DB011eB4063b8aac07`

**Before mainnet:** read [ADR-0002](docs/adr/ADR-0002-mainnet-readiness.md) for the current deployment boundary and archived consequence-ordered register. The headline items: all six protocol roles are currently one EOA; the Base Sepolia ZK verifier holds placeholder bytecode; `SovereignAgent`/`StateAnchor` are per-agent and non-upgradeable.

---

## Reference documentation

- **[docs/SPEC.md](docs/SPEC.md)** — normative protocol specification (canonical source)
- **[docs/WHITEPAPER.md](docs/WHITEPAPER.md)** — narrative and architecture
- **[docs/CONTROLS_MATRIX.md](docs/CONTROLS_MATRIX.md)** — audit controls map (HIPAA, NIST, OWASP, AIUC-1)
- **[docs/INTERFACE_CONTRACT.md](docs/INTERFACE_CONTRACT.md)** — cross-package schemas, ports, env vars, registration sequence
- **[docs/wiki/concepts/ontology.md](docs/wiki/concepts/ontology.md)** — ontology: shared vocabulary, guardrail stack, domain modules, version pinning
- **[docs/adr/ADR-0002-mainnet-readiness.md](docs/adr/ADR-0002-mainnet-readiness.md)** — current deployment boundary
- **[PRODUCTION_GAPS.md](PRODUCTION_GAPS.md)** — unbuilt requirements and disclosed limitations
- **[docs/TESTING.md](docs/TESTING.md)** — test pyramid and E2E scope
- **[docs/archive/](docs/archive/)** — historical specifications and design iterations (not normative)
- **[spec/ais-api/](spec/ais-api/)** — read-side wire specification (v1, frozen)

## Organization & Executive Inquiries

**Xibalba Solutions LLC**
- **Corporate Portal:** [https://xibalbasolutions.com](https://xibalbasolutions.com)
- **Executive Contact:** [jacob@xibalbasolutions.com](mailto:jacob@xibalbasolutions.com)
- **Direct Telephone:** `+1 (262) 864-1589`
- **Headquarters:** Wisconsin, United States
- **Commercial Verticals:**
  - **Integrity Protocol:** On-chain agent control layer, verifiable DIDs, and deterministic AIS feedback.
  - **Super-Cortex:** Local-first 3D graph memory, Merkle-attested provenance, and agent trajectory planning.
  - **Xibalba Shield:** Deterministic response governance, boundary gating, and host containment.

---

## Configuration & testing

Configuration: copy `.env.example` to `.env` (the docker-compose default
network is Base Sepolia); deployment addresses live in
`deployments.baseSepolia.json` / `deployments.local.json` (the latter written
by `make chain`). Per-package setup details are in `AGENTS.md` and each
package's README. Never commit secrets or private keys.

Testing: `make check` runs all five package suites plus documentation
lint/TOC checks; per-package commands are tabled in `AGENTS.md`, and the
test pyramid/E2E scope is in `docs/TESTING.md`. For live-behavior validation
use the deployed endpoints first (see Canonical documents above); localhost
is for undeployed local changes.

## License

MIT.
