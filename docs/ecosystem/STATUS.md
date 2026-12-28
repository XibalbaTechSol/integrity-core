# Integrity Ecosystem Status

**As of:** 2026-12-28
**Execution authority:** [`INTEGRITY_ECOSYSTEM_PLAN.md`](INTEGRITY_ECOSYSTEM_PLAN.md)
**Normative protocol authority:** [`../SPEC.md`](../SPEC.md), as recorded in
[`../DOCUMENT_STATUS.yaml`](../DOCUMENT_STATUS.yaml)

This is a bounded status summary, not a replacement for the execution plan, protocol
specification, or production-readiness evidence. A claim here is only as strong as the linked
source. `PLANNED`, `BLOCKED`, and `UNVERIFIED` work is not presented as shipped capability.

## Current outcome

The ecosystem is in an execution-phase simplification: Integrity remains the trust substrate;
Shield and Cortex remain independently operable products; the console and lab are separate
repository boundaries. Local operation must not depend on an oracle, public chain, vendor, or
hosted service being available.

The execution plan is prose-gated and carries no checkbox register, so there is no
machine-counted progress number to regenerate; the phase table below is the progress
record. (`scripts/plan_progress.py` counts `- [ ]`/`- [x]` items when a plan carries
them, and reports zero rather than crashing when it does not.)

## Phase status

| Area | Status | Evidence / boundary |
|---|---|---|
| A0 Preconditions | Partial | Tooling and repository hygiene work is recorded in the execution plan; the remaining owner gates are open. |
| A1 Clear the ground | Complete | Removed/deferred surfaces were split or cut as recorded by the plan; deployment and production claims remain separately verified. |
| A2 SDK core | Complete | Core JCS, Merkle, signed-pack, decision, receipt, and connector-boundary work is merged and locally validated. |
| A3 Shield and Cortex | Complete | Shield privacy/JCS work and Cortex identity/JCS work are merged; Cortex's CI pin repair (#34) is merged and CI is green on `main`. |
| A4 Minimal kernel patch | Complete (5/5) | Kernel patch items are checked in the execution plan. The kernel itself was archived 2026-11-16 (`../archive/2026-11/kernel-phase1/README.md`). |
| A5 Documentation | Complete | Authority merge, bounded summaries, documentation checks, wiki TOCs, Markdown inventory, readiness consolidation, and the parked policy-pack branch disposition are recorded. |
| A6 SaaS seams | Complete | All eight local-first SDK/API seams are implemented: identity, registration, pack pinning, receipt queueing, offline verification, Cortex store identity, entitlements, and aggregate-only usage/audit metrics. Billing and hosted control planes remain out of scope. |
| Gate A | Complete (12/12) | Builds, all six Shield sub-items, Cortex, Docs, and Identity are checked with fresh evidence. Identity closure quarantined the final two legacy orphan slots while their owning services were stopped; all three registered agent identities resolve from the external profile-namespaced store, and both services restarted without regenerating legacy keys. See the gate checklist in the execution plan. |
| A7 DecisionTrace and Jev foundation | Complete (16/16) | SDK DecisionTrace landed (#160); provider-outage/tamper coverage with operator-readable reason codes landed in xibalba-shield#47; the Settings browser flow (desktop and 390px, control plane mocked at HTTP) landed in xibalba-shield#54. Jev analysis fields are bounded to a closed vocabulary (#176). |
| B0 SaaS productization | Not started (0/19) | The tenancy, roles, device-enrollment, entitlements and retention lift for both the Shield and Cortex slices. Largest unstarted block in the plan. |
| B1 Packs, adapters, conformance kit | Complete (8/8) | Golden pack hashes and the sample-adapter conformance kit pass (`test_core_pack_fixtures.py`, `test_core_adapter_conformance.py`). |
| B2 Gates emit receipts | Complete (3/3) | Shield: gate daemon (xibalba-shield#46); signed, chained, checkpointed receipts (#48, strict by default #49, on the SDK's shared writer #50). BCC: signed-pack port and loading with dual-run behind flags (default off), strict signed receipts for authenticated decisions (#169). Both gates run the shared decision-contract vectors in their own CI (#171, xibalba-shield#51), which found and closed two fail-opens in Shield. "Atomic loads" means all-or-nothing; BCC can replace its pack at runtime (`POST /v1/admin/policy-pack/reload`, old pack kept on failure; not a zero-downtime guarantee; each reload attempt is itself a signed receipt, #176). |
| B2a Jev-assisted DecisionTrace | Complete (8/8) | Cortex PR #84 adds the durable hash-bound advisory retry queue and configurable Jev endpoint; its Python and full viewer Playwright CI passed. Shield PR #65 closes endpoint credential/query/fragment validation; backend and browser checks passed. The viewer renders probabilities, Merkle evidence and the no-causality boundary. |
| B3 Claude Code hooks | Complete (3/3) | `integrity hooks install` writes the DID file, marker-tagged hooks, and is idempotent. `--gate bcc` is the working path; `--gate shield` enforces only while `shield gate-daemon` is running; otherwise it fails open with a stderr warning (see B2). |
| B4 Verifiable evidence | Mostly complete (5/6) | Dedicated protocol evidence anchor, queued-receipt anchoring and `integrity verify` with DecisionTrace checks landed in integrity-core #163; closed receipt epochs are anchored on-chain so removing one is detectable (#175, off by default, dedicated contract via `BCC_RECEIPT_ANCHOR_CONTRACT_NAME`, #176). The owner approved a Base Sepolia anchor broadcast on 2026-11-03 and the exact script passed an Anvil dry run. No live transaction has been sent; a rotated testnet-only signer with owner-only permissions is required first. |
| B5 Telemetry policy | Partial (7/8) | DecisionTrace/Jev negative tests now cover raw prompts, completions, chain-of-thought, tool payloads, secrets and provider-returned content. The `regulated` default and `hipaa` edge-derived signals remain open. |
| B6 Pilot packaging | Not started (0/6) | Tenant-scoped pilot, retention/purge/export, operator health and teardown still need an end-to-end synthetic-data run. |
| B7 Revenue-facing exports | Not started (0/3) | Vanta and OCSF exports remain open. |
| Gate B-local | Partial (4/16) | The four checked items are the two Jev trace criteria and the two pack criteria. Enforcement, evidence, data-boundary, tenancy and resilience criteria are open. |
| AIS closed loop | Partial | Scoring half: multiplicative reward is canonical in the SDK and Oracle (#205); the control zone is judged against the agent's tier under a selectable zone policy, default `per_tier` (`AIS_ZONE_POLICY`). Enforcement half, both default-off: BCC zone gate (#206) and Shield gate zone mask with a sensor-silence fault (xibalba-shield#92). Local scorer: `integrity_sdk.core.ais_local` computes a compliance-only AIS and zone from a gate's own receipts (L0, no Oracle). Open: no deployed gate has a mode switched on; Shield's gate uses it as `--zone-provider ais` (xibalba-shield#93), closing the loop at L0; Shield observations are not an AIS input. |
| Phase C | In progress (1/42) | The Jev approval boundary is verified; modular crypto-agility (`ed25519`, NIST FIPS 204 `ml-dsa-44`/`65`/`87`, composite `hybrid-ed25519-ml-dsa-65`, `CryptoSuiteRegistry.sol` circuit-breaker; [`ADR-0003`](../adr/ADR-0003-modular-crypto-agility.md)) is shipped in source across SDK, CLI, BCC, Oracle, and contracts; kernel mediation, accounts/registration, verified memory, testnet cutover and remaining production trust gates are open. |

## Product boundaries

- **Integrity core:** SDK, contracts, Oracle/AIS, BCC/OPA, CLI, and the trust-bearing artifact
  contracts. AIS authority remains in Oracle/scoring-core; other products report operational and
  provenance metrics rather than recomputing AIS.
- **Shield:** local endpoint enforcement and signed evidence. It must continue enforcing during
  chain, Oracle, or hosted-service outages.
- **Cortex:** local governed memory, content, provenance, retention, retrieval, and evidence.
  It must continue storing and retrieving while anchoring is unavailable.
- **Integrity console:** operator UI and user API boundary after the A1 split.
- **PCA OS (`pca-os`):** downstream personal-care agency product (Nurse Rachel) that
  consumes the SDK, Shield, and Cortex; it holds no protocol authority.
- **Integrity lab:** frozen mirror for removed, historical, or deferred code; it is not a runtime
  dependency of the trust substrate.

## Verified foundations

- JCS/RFC 8785 is the SDK canonicalization authority for newly migrated hashed or signed data;
  legacy formats remain explicitly versioned where migration is not complete.
- Signed packs cover the files they evaluate, and pack loading verifies the trusted signature
  before enforcement uses the pack.
- Decision and receipt contracts define fail-closed behavior for missing, malformed, unknown, or
  incompatible decisions; no-match behavior is pack-declared.
- Agent private keys are kept outside harness roots; the root DID file is public identity
  material. See `integrity_sdk/did.py` and the execution-plan identity decision.
- Modular cryptographic suites (`integrity_sdk.crypto.suites`, Oracle `crypto::suites`,
  `CryptoSuiteRegistry.sol`) decouple packs, receipts, DIDs, and BCC commitments from fixed
  Ed25519 lengths while preserving 100% backward compatibility with existing v1 DIDs.
- Documentation TOCs pass `python3 scripts/wiki_toc.py --check` for all 35 canonical wiki pages.

## Open boundaries

The following are intentionally not implied by this summary:

- mainnet deployment readiness; the approved Base Sepolia evidence-anchor transaction remains pending a safe rotated signer;
- Oracle, BCC, public-chain, vendor, or hosted integration availability;
- HSM custody, tenant billing, entitlements, or production SaaS isolation;
- a completed Cortex migration before its branch is merged and independently verified;
- approval for any further testnet transaction (including fresh genesis) or any mainnet transaction.

For detailed blockers, use [`../../PRODUCTION_GAPS.md`](../../PRODUCTION_GAPS.md),
[`../adr/ADR-0002-mainnet-readiness.md`](../adr/ADR-0002-mainnet-readiness.md), the package source/tests, and the
evidence cited by [`../archive/2026-historical/EXECUTION_PLAN.md`](../archive/2026-historical/EXECUTION_PLAN.md) and [`INTEGRITY_ECOSYSTEM_PLAN.md`](INTEGRITY_ECOSYSTEM_PLAN.md).
