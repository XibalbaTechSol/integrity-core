# Integrity Protocol & Core Engine — Implementation Plan & Roadmap

**Version:** 3.0.0  
**Updated:** 2026-12-09  
**Status:** Authoritative Implementation Roadmap  
**Repository:** `XibalbaTechSol/integrity-core`  

---

## 1. Executive Summary

This roadmap supersedes all fragmented historical plans (`EXECUTION_PLAN.md`, `PRODUCTION_READINESS_PLAN.md`, and dated proposal files). It defines the single source of truth for the ongoing engineering execution of `integrity-core` and its integration with the Xibalba product suite.

---

## 2. Completed Milestones

- [x] **Core Overhaul & Legacy Deprecation:** Retired monolithic 7-primitives and experimental monolithic kernel. Implemented lean modular identity (`did:integrity`), graph memory, and smart custody.
- [x] **Agent Wallet Custody & Hook Invariant ($I_1$):** Deployed and audited `IntegrityHook.sol` (ERC-7579), `IntegrityGuard.sol`, and Safe session-key verification modules.
- [x] **Oracle Python Port Phase 1 (PR #254):** Ported `scoring-core`, cryptographic suites (Ed25519, Secp256k1, SHA-256), and domain configuration modules to pure Python 3.12 under `integrity-oracle/python/`.
- [x] **Modular Policy Packs:** Deployed declarative Rego policy packs for Base, BCC, and HIPAA compliance into `packs/`.

---

## 3. Active & Upcoming Milestones

### Milestone 1: Oracle Python Port Phase 2 (IN PROGRESS)
- [ ] Complete port of remaining Rust backend handlers (`otlp.rs`, `chain.rs`, `db.rs`, `openapi.rs`) into `integrity-oracle/python/`.
- [ ] Ensure 100% parity with legacy endpoints on Base Sepolia and local testnet.
- [ ] Retain legacy Rust implementations in `docs/archive/` or dedicated maintenance branch once Python engine achieves full test pass.

### Milestone 2: ERC-8004 AIS Feedback Loop & On-Chain Staking
- [ ] Wire automated AIS scoring updates to `AgentRegistry.sol` on Base L2.
- [ ] Connect automated stake slashing in `StakeVault.sol` upon verified cryptographic BCC breach receipts.
- [ ] Enable agent gasless off-chain registration with on-chain passport issuance.

### Milestone 3: Ecosystem Consistency & Developer Onboarding
- [ ] Maintain consistent `console/` and `backend/` decoupled architecture across all companion repos.
- [ ] Complete continuous wiki verification via `scripts/wiki_linter.py` and `scripts/wiki_toc.py`.
- [ ] Maintain Day 1 Developer Onboarding standard (`docs/ONBOARDING.md`).

---

## 4. Testing & Verification Standard

- **Python Test Suite:**
  ```bash
  uv run pytest
  ```
- **Smart Contracts (Foundry):**
  ```bash
  cd contracts && forge test
  ```
- **Documentation Verification:**
  ```bash
  python3 scripts/wiki_linter.py
  python3 scripts/wiki_toc.py --check
  ```
