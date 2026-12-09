# Developer Onboarding Guide

Welcome to the **Integrity Protocol** core development team at **Xibalba Solutions LLC**.

This guide provides everything you need to set up your environment, understand our architecture, adhere to our strict repository workflows, and start shipping high-integrity software on Day 1.

---

## 1. The Core Repository Suite

Xibalba engineering is organized around five core software repositories:

1. **`integrity-core`:** The foundational trust/compliance layer. Contains smart contracts, BCC Middleware, the scoring Oracle, SDK, CLI, and ZKP verifiers.
2. **`super-cortex`:** The sovereign agent memory and cognitive graph. In-process provenance store, R-GCN traversal, active inference, and 3D visualization.
3. **`xibalba-shield`:** Enterprise agent security and EDR. Split-plane A2A agent firewall, eBPF telemetry, local loopback API, and cross-platform desktop/mobile defense.
4. **`integrity-console`:** The glass-cockpit operator interface and auditor window (`console/` React frontend and `backend/` FastAPI service).
5. **`personal-care-agency-os` (`nurse-rachel`):** Flagship enterprise pilot platform white-labeled for Medicaid Personal Care Agencies (Heritage Health Services LLC).

---

## 2. Non-Negotiable Workflow Standard (`WORKFLOW.md`)

> [!CAUTION]
> All developers must strictly follow `/home/xibalba/.hermes/WORKFLOW.md`. Never violate these rules:
>
> 1. **Base Repositories are Read-Only:** `~/Projects/<repo>` must remain clean and on its declared branch (`main`). Never edit, build, or develop directly in `~/Projects/<repo>`. Live services and daemons run from these checkouts.
> 2. **Always Use Worktrees:** All feature work must happen inside a worktree created by `xb-wt start <repo> <type>/<topic>`. Worktrees reside under `/mnt/storage/xibalba/Projects/worktrees/<repo>/<topic>`.
> 3. **Never `git stash`:** The git stash stack is shared across worktrees. Use a WIP commit instead.
> 4. **No Bare Pushes:** Use `xb-wt push` to push branches with explicit refspecs and verification.
> 5. **Merge Only on Green CI:** PRs are merged only after all automated CI checks pass.
> 6. **Retire Workspaces Cleanly:** Run `xb-wt finish` to retire merged workspaces and delete local feature branches.

---

## 3. Developer Toolchain Setup

Ensure the following tools are present on your development machine:
- **Python 3.12+** with `uv` package manager (`curl -LsSf https://astral.sh/uv/install.sh | sh`)
- **Node.js 22+** with `npm`
- **Rust & Cargo** (for contracts or low-level cryptographic verification)
- **Foundry** (`forge`, `cast`, `anvil`) for EVM smart contracts
- **Docker & Docker Compose** for local database and service testing
- **GitHub CLI (`gh`)** for pull request management

---

## 4. Key Architectural Concepts

### 4.1 Modular Agent Primitives
We deprecated older monolithic 7-primitives in favor of lean modular primitives:
1. **Identity:** Pure cryptographic Decentralized Identifiers (`did:integrity:<fingerprint>`).
2. **Graph Memory:** Anchored cognitive state in Super-Cortex.
3. **Smart Custody:** Invariant $I_1$ wallet security.

### 4.2 Invariant $I_1$ (Agent Wallet Custody)
- Agents never hold unconstrained raw private keys in plaintext memory.
- Keys are stored in AES-256 encrypted V3 keystores on disk.
- On-chain execution uses Safe Smart Accounts with restricted session keys.
- All on-chain calls are evaluated pre- and post-flight by `IntegrityHook.sol` (ERC-7579).

### 4.3 Multiplicative AIS Standard
$$0 \le \text{AIS} \le 1000$$
$$\text{AIS} = 1000 \cdot \left( S_{\text{grounding}}^{w_g} \cdot S_{\text{compliance}}^{w_c} \cdot S_{\text{sacrifice}}^{w_s} \cdot S_{\text{entropy}}^{w_e} \right)^{\frac{1}{\sum w}}$$
Any hallucination ($S_{\text{grounding}} = 0$) or compliance breach ($S_{\text{compliance}} = 0$) results in $\text{AIS} = 0$ and triggers economic slashing on Base L2.

---

## 5. Verification & Testing Cheat Sheet

Inside your active worktree:

```bash
# Python tests (BCC, SDK, CLI, Oracle)
uv run pytest

# Smart contract tests
cd contracts && forge test

# Run documentation linting
python3 scripts/wiki_linter.py
python3 scripts/wiki_toc.py --check
```

---

## 6. Official Resources & Documentation
- [System Specification](SPECIFICATION.md)
- [Implementation Roadmap](IMPLEMENTATION_PLAN.md)
- [Interface Contracts](INTERFACE_CONTRACT.md)
- [Ecosystem Overview](docs/ecosystem/ECOSYSTEM.md)
- [Wiki Index](docs/wiki/WIKI_INDEX.md)
