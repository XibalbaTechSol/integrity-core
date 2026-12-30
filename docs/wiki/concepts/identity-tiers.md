---
title: Identity Tiers (Stack) [BUILT]
created: 2026-12-29
updated: 2026-12-29
type: concept
tags: [identity, erc8004, did]
confidence: high
source_files:
  - contracts/src/framework/XibalbaAgentRegistry.sol
  - contracts/src/framework/AgentRegistry.sol
  - contracts/src/kernel/IntegrityERC8004Registry.sol
  - integrity-sdk/integrity_sdk/erc8004.py
  - integrity-oracle/backend/migrations/0015_erc8004_identity_bindings.sql
  - docs/wiki/concepts/identity-ceiling.md
---

**`[BUILT]`** — the three-layer identity stack is implemented. Lower layers are
authoritative; upper layers are projections and can never override them.

| Tier | Layer | Anchor | Authority |
|---|---|---|---|
| 1 | Sovereign identity | `did:integrity:…` (Ed25519) in `XibalbaAgentRegistry` / v3 `AgentRegistry` on Base | Source of truth: controller/guardian bound, `StateAnchor` memory root, AIS accrues here |
| 2 | Confined actor | `SovereignAgent` + primitive contracts | Policy-confined execution: BCC pre-execution gating, custody/spend limits, Shield containment enforced in code |
| 3 | Public passport | Canonical ERC-8004 Identity Registry record | Discovery, `agentWallet`, reputation/feedback portability, payments surface — a verified projection of Tier 1 |

## Table of contents

- [Invariants](#invariants)
- [Not the verification ladder](#not-the-verification-ladder)
- [Worked example (2026-12-29)](#worked-example-2026-12-29)

## Invariants

- **ERC-8004 never replaces the DID.** The Oracle stores only a verified
  projection (`erc8004_identity_bindings`, migration 0015); `XibalbaAgentRegistry`
  remains the source of truth the projection is checked against.
- **`agentWallet` points at confinement, not a raw EOA.** The SDK bridge
  (`integrity_sdk/erc8004.py`) resolves the bound `SovereignAgent` actor so the
  public wallet is policy-confined; a Safe multisig satisfies the same property
  (threshold custody) where no SovereignAgent is bound.
- **Registration documents carry the two-way binding:** a DID service backlink
  plus CAIP-10 `registrations` (`eip155:<chain>:<registry>` + tokenId), exactly
  the invariant the Oracle enforces. The soulbound `IntegrityERC8004Registry`
  façade is ERC-8004-*shaped*, deliberately non-conformant
  (`isERC8004Conformant() == false`) — see [identity ceiling](identity-ceiling.md)
  for the evidence ladder and the native-convergence gap register.

## Not the verification ladder

Stack tiers say *where identity lives*. The [identity ceiling](identity-ceiling.md)
says *how strongly it is verified* (AIS ceilings 600/850/1000 by evidence tier).
An agent can be fully Tier-3 in the stack (passport issued) while still Tier-1
on the ladder (no evidence beyond registration) — conflating the two axes is
the exact error this pair of pages exists to prevent. See also [AIS](ais.md)
and [DID](did.md).

## Worked example (2026-12-29)

Xibalba's own agent: Integrity DID `did:integrity:agent:55bw…` (Tier 1, Hermes
profile), confined execution via guardian-keyed Safe multisig on Base Sepolia
(Tier 2 boundary), canonical ERC-8004 record `84532:11887` with DID backlink,
owned by the Safe (Tier 3). Oracle binding row verification is pending the
deployed Oracle's restoration — the on-chain record is live and resolvable
regardless.
