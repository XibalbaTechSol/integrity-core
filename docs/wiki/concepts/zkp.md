---
title: Zero-Knowledge Proofs (ZKP) — Current Status
acronyms: [ZKP]
created: 2026-12-13
updated: 2026-12-13
type: concept
tags: [cryptography]
confidence: high
source_files:
  - contracts/src/oracle/IZkVerifier.sol
  - contracts/src/oracle/VerifierRegistry.sol
  - contracts/src/oracle/RejectAllZkVerifier.sol
  - contracts/src/oracle/ReputationRegistry.sol
---

> **Status: implementation being revisited.** There is no `integrity-zkp/`
> component, Noir circuit, or SDK prover in this repository today, and no
> real proof is verified on the testnet deployment. The verifier interfaces
> remain in code so a revisited implementation has a stable on-chain surface
> to land on. This stub is the current-status page; the historical proving
> pipeline design is archived at
> [`docs/archive/2026-12/wiki/concepts/zkp.md`](../../archive/2026-12/wiki/concepts/zkp.md)
> and
> [`docs/archive/2026-12/wiki/entities/integrity-zkp.md`](../../archive/2026-12/wiki/entities/integrity-zkp.md).

## Table of contents

- [What remains in code](#what-remains-in-code)
- [Testnet verifier](#testnet-verifier)
- [Revisiting implementation](#revisiting-implementation)

## What remains in code

- `contracts/src/oracle/IZkVerifier.sol` — the verifier interface:
  `verify(bytes calldata proof, bytes32[] calldata publicInputs) external view returns (bool)`,
  matching the signature Barretenberg's `bb write_solidity_verifier` emits
  for a Noir circuit. Callers depend on this interface, never on a concrete
  verifier implementation.
- `contracts/src/oracle/VerifierRegistry.sol` — per-agent (EIP-1167 clone)
  versioned pointer to whichever global `IZkVerifier` implementation the
  agent currently trusts; `verify` forwards to the pinned implementation.
- `contracts/src/oracle/RejectAllZkVerifier.sol` — the genesis verifier:
  answers every proof with `false`, so the ZK reputation boost is
  unreachable by construction rather than by configuration.
- `contracts/src/oracle/ReputationRegistry.sol` — still carries the ZK
  surface (`zkVerifier`, `submitZkAttestation`, ZK boost expiry), wired to
  the interface above.
- The Rust oracle hardcodes `zk_verified = false` on telemetry ingest
  (`integrity-oracle/backend/src/handlers.rs`); the AIS ZK boost is
  therefore inert today (see [AIS](ais.md)).

## Testnet verifier

The Base Sepolia verifier holds placeholder bytecode and does not verify
real proofs (see `README.md` honest gaps). Treat any ZK-boost claim as
unearned until a real verifier is deployed and exercised on-chain.

## Revisiting implementation

ZKP implementation is being revisited (owner decision, 2026-12-13) — the
archived pages above are historical design record for that work, not a
statement that ZKP is permanently dead. Until a circuit/prover lands back
in-tree and the testnet verifier is replaced, this page's status stands:
interfaces in code, placeholder on testnet, no proving pipeline.
