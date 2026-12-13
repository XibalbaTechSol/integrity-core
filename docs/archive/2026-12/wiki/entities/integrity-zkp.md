---
title: integrity-zkp [ARCHIVED / PARTIAL]
created: 2026-07-07
updated: 2026-12-13
type: entity
tags: [cryptography, zkp]
confidence: low
source_files:
  - docs/ecosystem/INTEGRITY_ECOSYSTEM_PLAN.md
  - contracts/src/oracle/IZkVerifier.sol
  - contracts/src/oracle/RejectAllZkVerifier.sol
  - contracts/src/oracle/VerifierRegistry.sol
---

> **[ARCHIVED 2026-12-13]** Archived from `docs/wiki/`; ZKP implementation being revisited, verifier interfaces remain in code (`contracts/src/oracle/IZkVerifier.sol`, `VerifierRegistry.sol`, `RejectAllZkVerifier.sol`), testnet verifier placeholder. There is no `integrity-zkp/` component in this repo today. Current status stub: `docs/wiki/concepts/zkp.md`. Do not implement from this page.

> **[ARCHIVED / PARTIAL]** The Noir circuit was moved to `integrity-lab`; only the
> on-chain verifier interfaces remain in `integrity-core`, and the deployed testnet
> verifier is placeholder bytecode. The circuit description below is historical.

## Table of contents

- [Overview](#overview)

## Overview

The zero-knowledge attestation circuit: proves an agent knows the secret
behind its published identity commitment, and that it committed to a
specific intent hash under a given nonce — without revealing the secret or
full intent payload. Written in Noir, proven with Barretenberg (real
toolchain, real proofs — not a mock).

**Hash function: Pedersen** (`std::hash::pedersen_hash`), not SHA-256, for
in-circuit commitments — cheaper in-circuit, and the convention already used
by comparable circuits. The outer [BCC](../../../../wiki/concepts/bcc.md) wire object's
`intended_state_hash` stays SHA-256 (a different, unrelated hash used for the
Ed25519 signature over the wire payload) — **this two-hash split is a
load-bearing decision every consumer of this circuit must replicate exactly**
(byte→Field reduction, Pedersen array ordering, domain-separation tags
`DOMAIN_IDENTITY=1` / `DOMAIN_INTENT=2` — see the package README for the
precise formula).

Circuit constraints (`src/main.nr`):
1. `pedersen_hash([1, secret_key]) == agent_id_commitment` — identity binding.
2. `pedersen_hash([2, secret_key, intent_payload_hash, nonce, chain_id, verifying_contract, bcc_leaf]) == intent_commitment` — intent, deployment, and event binding.
3. The public `nonce`, `chain_id`, `verifying_contract`, and `bcc_leaf` are included in the
   intent commitment, preventing replay across a Behavioral Commitment Chain
   position, chain, or protocol deployment.
4. `nonce != 0`, `chain_id != 0`, and `verifying_contract != 0` — defensive.

Explicitly out of scope (documented, not silently skipped): this is not a
full Ed25519 signature-verification circuit — that needs non-native
Curve25519 field arithmetic. This circuit proves *possession* of the secret
behind a published commitment, not a full signature check in-circuit.

Real, run commands (`nargo test` — 7/7 circuit tests pass, including 6 negative
`should_fail` cases; `nargo compile` → `bb write_vk` → `bb prove` → `bb
verify` — verified success and a negative-control failure; `bb
write_solidity_verifier` → 2465-line generated Honk verifier). Full
transcripts in the package's own `README.md`.

**Flagged for [contracts](../../../../wiki/entities/contracts.md) to reconcile**: `bb` 5.0.0-nightly's
default proving scheme is UltraHonk, not classic UltraPlonk — the generated
verifier file is still named `UltraPlonkVerifier.sol` to match the path the
[interface contract](../../../../INTERFACE_CONTRACT.md) expects, but it has
`NUMBER_OF_PUBLIC_INPUTS=14`: six logical public inputs
(`agent_id_commitment`, `nonce`, `intent_commitment`, `chain_id`,
`verifying_contract`, and `bcc_leaf`) plus eight Honk accumulator/pairing-point inputs. Callers
must pass Barretenberg's public-input output through verbatim rather than assume
that only the six logical inputs reach the verifier.

Related: [ZKP pipeline](../../../../wiki/concepts/zkp.md), [BCC](../../../../wiki/concepts/bcc.md).
