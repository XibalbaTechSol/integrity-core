# Integrity Protocol & Core Engine — System Specification

**Version:** 3.0.0  
**Updated:** 2026-12-09  
**Status:** Authoritative (Normative Specification)  
**Repository:** `XibalbaTechSol/integrity-core`  

---

## 1. Executive Summary & Philosophy

**Integrity Protocol** is the mathematically grounded trust and compliance framework for autonomous artificial intelligence agents.

In traditional agent systems, execution is open-loop statistical sampling:
$$P(w_t \mid w_{<t})$$
Without deterministic physical bounds, stochastic sampling inevitably leads to hallucination, goal misalignment, unauthorized privilege escalation, and catastrophic regulatory liability.

Integrity Protocol transforms agent execution into a **closed-loop feedback-controlled dynamical system**:
- **Continuous State Telemetry:** Agents sign runtime execution spans ($s_t$) bound to a cryptographic identity.
- **Pre-Execution Gating:** Bounded Context Constraints (BCC) evaluate agent intent vectors against zero-trust policy packs before any external tool, database, or API is touched.
- **Autonomous Integrity Score (AIS):** Multiplicative zero-tolerance scoring function ($0 \le \text{AIS} \le 1000$):
  $$\text{AIS} = 1000 \cdot \left( S_{\text{grounding}}^{w_g} \cdot S_{\text{compliance}}^{w_c} \cdot S_{\text{sacrifice}}^{w_s} \cdot S_{\text{entropy}}^{w_e} \right)^{\frac{1}{\sum w}}$$
  A failure in any core dimension collapses the score to zero ($S_i = 0 \implies \text{AIS} \equiv 0$).
- **Dual-Witness Evidence & Merkle Anchoring:** Bilateral cryptographic receipts committed in verifiable Merkle batches to Ethereum L2 (Base).

---

## 2. Architecture & Overhaul Changes

> [!IMPORTANT]
> **Architectural Changes (Late 2026 Overhaul):**
> 1. **Removal of Legacy 7-Primitives:** The older on-chain monolithic registry of 7 separate agent primitives was deprecated and deleted in favor of lean, modular primitives: **Identity (`did:integrity`), Wallet Custody ($I_1$), and Graph Memory**.
> 2. **Kernel Modularization:** The experimental monolithic kernel was removed from active `main` execution paths. Execution policies and custody gating are enforced via clean modular contracts (`IntegrityHook.sol`, `IntegrityGuard.sol`, and safe session-key modules) rather than an unswappable monolithic kernel.
> 3. **Python Oracle Port:** The Rust-based oracle backend is ported to Python (`integrity-oracle/python/`) for architectural uniformity across the data science, machine learning, and agent stack.

```mermaid
flowchart TD
    subgraph AgentRuntime["Agent Execution Space"]
        Agent["Autonomous Agent (DID)"]
        SDK["Integrity SDK / CLI"]
        Memory["Super-Cortex / Graph Memory"]
    end

    subgraph DefenseGating["Security & Gatekeeping"]
        BCC["BCC Middleware v3 (FastAPI)"]
        Shield["Xibalba Shield (eBPF / A2A)"]
    end

    subgraph OracleEngine["Verification & Scoring Engine"]
        Oracle["Integrity Oracle (Python 3.12)<br/>AIS Scoring & Dual-Witness Verification"]
    end

    subgraph OnChainSettlement["On-Chain Settlement (Base L2)"]
        Registry["AgentRegistry (ERC-8004)"]
        Hook["IntegrityHook (ERC-7579)"]
        Vault["StakeVault (ITK Slashing)"]
        Anchor["ActionAnchor (Merkle Roots)"]
    end

    Agent --> SDK
    SDK --> Memory
    SDK -->|"Signed Intent"| BCC
    BCC --> Shield
    BCC -->|"Telemetry"| Oracle
    Oracle -->|"Epoch Batch"| Anchor
    SDK -->|"Execute Call"| Hook
    Hook --> Registry
    Hook --> Vault
```

---

## 3. Normative Identity & Wallet Custody ($I_1$)

### 3.1 3-Tier Identity Hierarchy
- **Tier 0 (Cryptographic):** `did:integrity:<hex-sha256-fingerprint>`. Pure Ed25519 or Post-Quantum hybrid keypair. Signs local spans, RFC 8785 canonical JSON intents, and BCC commitments.
- **Tier 1 (On-Chain CAIP-10):** Cryptographically bound to an EVM Smart Account / Safe on Base L2 (`eip155:84532:0x...`).
- **Tier 2 (Public Passport / ERC-8004):** Modular agent registration NFT with public AIS reputation score, capabilities, and slashable bonded stake.

### 3.2 Invariant $I_1$ (Agent Wallet Custody)
Agents must never hold unconstrained raw private keys in plaintext memory. Key operations are secured through:
1. **Encrypted V3 Keystores:** Hardware or passphrase-protected keystores on disk.
2. **Safe Smart Account Modular Session Keys:** Restricted permissions, spending limits, target contracts, and time-bounded sessions.
3. **ERC-7579 `IntegrityHook.sol`:** Evaluates agent AIS and policy constraints in `preCheck` / `postCheck`. Any unauthorized transaction or policy breach halts execution and slashes stake.

---

## 4. Repository Directory Structure

```
integrity-core/
├── bcc_middleware/          # Bounded Context Constraint interception engine (FastAPI)
├── contracts/               # EVM Smart Contracts (Foundry, Solidity 0.8.28)
│   ├── src/framework/       # AgentRegistry, LineageRegistry, PrimitivesFactory
│   ├── src/wallet/          # IntegrityHook, IntegrityGuard, SafeAccountVerifier
│   └── src/trust/           # StakeVault, AISRegistry, ActionAnchor, PolicyRegistry
├── integrity-cli/           # Developer command-line tool (Python / Typer)
├── integrity-oracle/        # Verification oracle & AIS scoring engine (Python 3.12)
│   ├── python/              # Primary Python scoring core, crypto, and telemetry handlers
│   └── backend/             # Legacy Rust backend (under Python port phase 2)
├── integrity-sdk/           # Python agent integration SDK & runtime hooks
├── integrity-zkp/           # Zero-Knowledge proof verifiers and circuits
├── packs/                   # Policy packs (BCC, Base, HIPAA, Financial)
├── docs/                    # Architectural documents, guides, and runbooks
├── spec/                    # Invariant specifications and schema contracts
├── README.md                # Repository onboarding guide
├── SPECIFICATION.md         # Authoritative protocol specification (this document)
└── IMPLEMENTATION_PLAN.md   # Unified cross-product execution roadmap
```

---

## 5. Conformance Requirements

1. **RFC 8785 Canonical JSON:** All signed telemetry, BCC commitments, and proof manifests MUST be formatted using RFC 8785 canonical serialization before hashing.
2. **Multiplicative Scoring:** AIS implementations MUST strictly enforce zero-collapse on compliance or grounding violations.
3. **Fail-Closed Gatekeeping:** If BCC Middleware, policy engines, or oracles become unreachable, autonomous actions with external side effects MUST fail closed.
