---
title: ZK-ML Model-Inference Verification [PLANNED]
created: 2026-07-09
updated: 2026-12-13
type: concept
tags: [cryptography]
confidence: low
source_files:
  - README.md
  - docs/ecosystem/INTEGRITY_ECOSYSTEM_PLAN.md
---

**`[PLANNED]` — not built.** The root `README.md`'s "Advanced primitives"
section names this explicitly: proving an agent's output came from a
*specific, authorized* model — without revealing the model's weights — via
a dedicated Noir inference circuit plus a `ZKModelRegistry.sol` contract.
Neither exists in this repo.

## Table of contents

- [Not the same thing as today's ZK layer](#not-the-same-thing-as-today-s-zk-layer)
- [Why it's out of scope for now](#why-it-s-out-of-scope-for-now)

## Not the same thing as today's ZK layer

Easy to conflate with the [ZKP layer](zkp.md) — they prove
different things. The former circuit
([integrity-zkp [ARCHIVED]](../../archive/2026-12/wiki/entities/integrity-zkp.md), Noir/Barretenberg, since moved to `integrity-lab`; ZKP implementation being revisited, verifier interfaces remain in code) proved *possession of a secret behind a published
identity/intent commitment* — it says nothing about which model produced a
given output. Model-inference verification would need to prove
*correctness of a specific computation* (a forward pass through specific,
committed weights), a fundamentally larger circuit — the old wiki's sketch
proposed a simple multi-layer-perceptron inference circuit as a starting
point, with private `weights`/`input` and public `model_hash`/`output`.

## Why it's out of scope for now

Circuit complexity for real model inference (even a small MLP) is far
beyond the identity/intent-binding circuit's constraint count; the old
design explicitly proposed restricting it to "Institutional Tier"
(see [identity-ceiling](identity-ceiling.md), itself built — see identity-ceiling [BUILT]) tasks only,
given the cost. No `ZKModelRegistry.sol`, no inference circuit, and no SDK
proof-generation hook for this exist anywhere in `contracts/` or
this repo today — nothing here should be read as in progress.

Related: [ZKP current status](zkp.md), [integrity-zkp [ARCHIVED]](../../archive/2026-12/wiki/entities/integrity-zkp.md).
