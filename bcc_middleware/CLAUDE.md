# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

FastAPI service implementing the "Behavioral Commitment Chain" (BCC) — the
pre-execution policy gate of Integrity Protocol. Agents (via `integrity-sdk`
/ `integrity-cli`) POST a signed intent commitment to `POST /v1/bcc/intercept`
before executing an action; this service authorizes or denies, then the
agent proceeds only on authorization. It also runs periodic background loops
that (1) flush non-empty partial Merkle batches for low-traffic agents and
(2) push oracle-computed
reputation scores on-chain and raise slashing disputes — the only place in the
monorepo that closes those loops (see `app/main.py::_anchor_flush_loop` and
`app/reputation.py`).

Sibling packages: see `/home/xibalba/Projects/integrity-core/CLAUDE.md` for
the full monorepo. `docs/INTERFACE_CONTRACT.md` at the repo root is the
binding cross-package spec (§4.2 commitment schema, §6 deployments file, §7
OPA integration) — read it before changing any schema/endpoint/env var this
package shares with `integrity-sdk`, `integrity-cli`, `integrity-oracle`, or
`contracts`.

## Commands

```bash
uv sync                                          # install deps
cp .env.example .env                             # then edit as needed

opa run --server --addr=127.0.0.1:8181 policies/ # 1. real OPA server
anvil --port 8545                                # 2. local chain (for BAA check / anchoring)
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000   # 3. the service

opa test policies/ -v                            # 48 OPA policy unit tests (2026-10-10)
uv run pytest -q                                 # 369 tests (2026-10-11) — see below
uv run pytest tests/test_merkle.py::test_name    # single test
```

The pytest suite is self-contained: `tests/conftest.py`'s `anvil_chain`
fixture starts its own throwaway `anvil` subprocess per session and deploys
fixture contracts (`tests/fixtures/foundry/src/MockBAARegistry.sol` and
`MockV3Singletons.sol`, mocks of the v3 `AgentRegistry`, `TrustConfig`,
`StakeVault`, `AISRegistry` and `ActionAnchor`, compiled via a real `forge build`)
against it, wired as the real singletons are, with a session deployments file
naming them; `real_opa_server` / `always_allow_requires_baa_opa_server` fixtures start
real `opa run --server` subprocesses loaded with either the actual
`policies/*.rego` or a trivial throwaway policy. You do **not** need OPA or
anvil already running to run `pytest` — only to run the service itself.
`forge` and `opa` binaries must be on `PATH` for the fixture-contract build
and the OPA subprocess to work.

Docker: `docker build -t bcc-middleware .` matches the root
`docker-compose.yml`'s `bcc-middleware` service (port 8000, depends on `opa`
and `oracle-backend`). The image's `CMD` is `uv run --no-sync ...`: plain `uv run` re-syncs at every start and tries to
download the dev group (pytest) into the production image. `docker-compose.anchor-dev.yml` is a local-stack overlay (receipts plus
anchoring, tiny epochs). Put epoch roots on their own contract with `BCC_RECEIPT_ANCHOR_CONTRACT_NAME`; the evidence anchor also
receives BCC's own Merkle sub-roots, and an audit given every root there reports one as a removed epoch.

## Architecture

### Request pipeline (`app/main.py::run_intercept`)

`POST /v1/bcc/intercept` runs a fixed, ordered gauntlet — each stage is
cheapest-and-most-certain-first:

```
0. pydantic schema validation (app/schemas.py)
1. circuit breaker check (app/circuit_breaker.py)   -- cheap, no I/O, checked first
2. Ed25519 signature verification (app/canonical.py) -- untrusted agent_id -> hard deny
3. nonce replay check (app/nonce_store.py)           -- monotonic per-agent nonce
4. freshness / timestamp window check
4b. active quarantine check (app/quarantine.py)      -- denies only on a POSITIVELY
    CONFIRMED locked-stake dispute; fails OPEN (unlike step 6) since it runs on every
    request, not just a narrow intent class -- see app/quarantine.py's docstring
4c. ontology gate (app/ontology_gate.py) -- OFF by default (BCC_ONTOLOGY_GATE_MODE).
    Projects the signed commitment to an xb:ActionProposal graph (xibalba-ontology v0.7.0,
    pinned by git commit rev), runs the closed SHACL shape + agent-registered / action-authorized /
    zone-permits-action ASK preconditions over a TTL authority snapshot BEFORE policy.
    Fail-closed on unavailable inputs; only ONTOLOGY_NOT_AUTHORIZED trips the breaker.
    Requires BCC_ONTOLOGY_TENANT_ID + BCC_ONTOLOGY_GRANTS_FILE to start in shadow/enforce.
5. policy evaluation (app/main.py::_policy_outcome)   -- FAIL CLOSED if the engine is unreachable.
    Default engine: bcc.rego via app/opa_client.py. Optional: the SIGNED PACK (app/pack_policy.py),
    dual-run beside bcc.rego or, with BCC_POLICY_ENGINE=pack, deciding alone -- see below
5a. AIS control-zone gate (app/ais_zone.py) -- OFF by default (BCC_AIS_ZONE_MODE). Restricts the action
    class (read/draft/execute/escalate) by the agent's oracle-computed zone; README "AIS control-zone gate"
6. on-chain BAA check, only if OPA says requires_baa -- FAIL CLOSED if can't verify
   (app/baa.py, real eth_call via web3.py)
7. admit to Merkle batch + best-effort on-chain anchor -- NOT a gate (app/merkle.py, app/anchor.py)
```

**The one property to preserve in any change here: fail-closed vs.
best-effort.**
- Steps 5–6 are *authorization* decisions. Any failure to positively confirm
  "allowed" / "BAA active" — OPA down, malformed response, chain RPC down,
  contract not deployed — **denies** the request. There is no error path
  that approves.
- Step 7 (Merkle anchoring) runs *after* authorization is already decided.
  Its failure is logged, never surfaced as a denial of an
  already-authorized action.
- The circuit breaker (`app/circuit_breaker.py`) only counts violations
  *attributable to the agent* (bad signature, replay, an actual OPA denial,
  an inactive BAA). Infra being down (OPA/chain unreachable) denies the
  request but never trips the breaker — otherwise an OPA outage would lock
  out every well-behaved agent. An `AIS_ZONE_RESTRICTED` denial never trips
  it either: a demoted agent did not attempt a violation.

Every deny path encodes its reason as `SOME_CODE: detail` in the response
`reason` field (`BCC_INVALID_SIGNATURE`, `BCC_NONCE_REPLAY`, `BCC_EXPIRED`,
`AGENT_QUARANTINED`, `BCC_POLICY_ENGINE_UNAVAILABLE`,
`OPA_REJECTION`, `AIS_ZONE_RESTRICTED`, `ONTOLOGY_SHAPE_INVALID`, `ONTOLOGY_NOT_AUTHORIZED`,
`ONTOLOGY_ZONE_RESTRICTED`, `ONTOLOGY_GATE_UNAVAILABLE`, `BAA_INACTIVE`, `BAA_CANNOT_VERIFY`, `CIRCUIT_BREAKER_OPEN`) so
callers/tests can pattern-match on failure category.

### Signed policy pack (`app/pack_policy.py`, `app/clinical_allowlist.py`) -- B2 stage 2

`policies/bcc.rego` is being replaced by the signed pack `packs/bcc` (design and findings:
`docs/design/bcc-shared-pack-migration.md`; operations: `docs/runbooks/bcc-policy-pack.md`). With no pack
configured nothing changes. `BCC_POLICY_PACK_DIR` turns on **dual-run**: the pack is evaluated beside
`bcc.rego` on every request, disagreements are logged (`POLICY DIVERGENCE`) and counted on `/health`, and
`bcc.rego` still decides -- the pack cannot change a response in this mode. `BCC_POLICY_ENGINE=pack` makes the
pack decide; **loading is fail-closed** (the service refuses to start if the pack does not verify, rather than
deciding with a different policy), **evaluation is fail-closed** (an unreachable or forgetful pack OPA denies as
`BCC_POLICY_ENGINE_UNAVAILABLE` and never charges the agent's circuit breaker).

Things that will bite if forgotten:
- The pack needs its **own OPA** (`BCC_PACK_OPA_URL`, no fallback to `OPA_URL`): the SDK installer owns and
  replaces every policy under one id prefix and every gate's pack file is `policy.rego`.
- `requires_baa` is **not a policy output** under the decision contract. It is the constant
  `pack_policy.CLINICAL_INTENT_TYPES`, pinned to `bcc.rego` and the pack by `tests/test_pack_policy.py`; a sixth
  clinical type must be added in all three places or the BAA check is silently skipped.
- The clinical allowlist is a **hot-reloaded file** in pack mode (`BCC_CLINICAL_ALLOWLIST_FILE`), and an invalid
  file authorizes no extra agents -- it deliberately does *not* keep the last good list, because that would
  leave a revoked agent authorized. `PUT /v1/admin/clinical-allowlist` returns 409 in pack mode.
- `/v1/admin/*` requires `Authorization: Bearer $BCC_ADMIN_TOKEN` (`require_admin`; unset = 503, token under 32
  characters stops startup). The operational hooks (reputation sync, anchor flush, spool retry) use the same token.
- The pack can be replaced at runtime: `POST /v1/admin/policy-pack/reload {"expected_pack_hash"}` (admin token). Verified first,
  named by hash, old pack kept on any failure; each decision uses ONE pack snapshot (`PackPolicy.decide_sync`), and
  `_reinstall_if_forgotten(pack)` must never re-install a pack that is no longer the enforced one. Trusted signers and the
  pack OPA URL stay startup configuration. Update `BCC_POLICY_PACK_HASH` when you reload if you pin it. With receipts on, every
  reload attempt (installed, unchanged, refused) is a `gate.pack_reload` receipt in the same log; its failure never undoes the swap.
- `Settings.__post_init__` must stay a single method; a second definition silently replaces the first.

### Signed decision receipts (`app/gate_receipts.py`) -- B2 stage 3

With `BCC_RECEIPT_DIR` set, every decision made AFTER the signature verifies gets a signed, chained, checkpointed
receipt (SDK `GateReceiptWriter`; format = `integrity_sdk.core.receipts`). Rules that will bite if forgotten:
- **Authenticated only.** Breaker / chain mismatch / bad-signature denials get no receipt (`_Trace.authenticated`),
  because the agent id on them is unproven. Do not widen this.
- **Allow receipt is written BEFORE admission** (step 6b). Strict (default): failure denies as
  `BCC_RECEIPT_UNAVAILABLE`, never charges the breaker. Shadow never blocks. Denials are recorded after the fact by
  `_attach_receipt` and a failure to record one never changes the response.
- The receipt's `pack_hash` is the policy that DECIDED: the pack hash in pack mode, `NO_PACK_HASH` under `bcc.rego`
  (also in dual-run, where the pack is advisory).
- An unusable log or key refuses start (`_init_receipts`). Runbook: `docs/runbooks/bcc-policy-pack.md` section 5.

### Score checkpoint loop (`app/reputation.py`, `app/scoring_loop.py`)

A background asyncio task (started in `app/main.py`'s lifespan, interval
`SCORE_SYNC_INTERVAL_SECONDS`) that lists every agent from the oracle
(`GET /v1/agents`), resolves each one's actor from `AgentRegistry.resolveDID(did).actor`
(no actor = skipped with `NO_ACTOR`, no transaction), and posts its oracle-computed
AIS to `AISRegistry.postCheckpoint(actor, scoreBps, windowEnd, evidenceRoot, releasable)`
(signer holds `SCORER_ROLE`; AIS 0..1000 is posted as basis points, 850 -> 8500). A post
calls `StakeVault.onCheckpoint`, which can latch a freeze. If the oracle's flagged-telemetry
ratio crosses `DISPUTE_FLAGGED_RATIO_THRESHOLD` over the lookback bucket it raises
`StakeVault.raiseDispute(actor, ...)` (`DISPUTER_ROLE`, subject to a per-agent cooldown). `POST /v1/reputation/sync` triggers one cycle manually
(ops/test hook). This lives in `bcc_middleware` rather than a new service
because on today's single-operator testnet deployment, the oracle-signer,
disputer, and this service's existing `ANCHOR_SIGNER_PRIVATE_KEY` are the
same key — see `app/reputation.py`'s module docstring for the full
reasoning, including why automated dispute-raising is safe (raising only
*holds* stake; an admin-gated `resolveDispute` decides any burn).
The score posted must be the Oracle-authoritative, tier-capped AIS scaled to basis
points. Never reconstruct it from `components`/`weights`: `integrity-oracle/scoring-core`
is the sole geometric formula implementation — see
`scoring_loop.py::_score_bps_from_ais_response`.

### Config (`app/config.py`)

Single `Settings` dataclass, entirely env-var driven (`.env` via
`python-dotenv` for local dev), see `.env.example` for the full set and
defaults. `Settings.contract_address(name)` resolves a deployed address from
`DEPLOYMENTS_FILE` (default `../deployments.local.json`), checking
`singletons` → `cloneTemplates` → legacy flat `contracts` in that order.
Everything on chain is a singleton in that file: `AgentRegistry` (actor resolution,
`app/chain.py::resolve_agent_actor`), `AISRegistry`, `ActionAnchor`, and the `StakeVault`
read through `AgentRegistry.trustConfig()`. Nothing is resolved through the oracle's
`primitives` any more (v2 graph deletion slice D2).

**Admin authentication.** Every `/v1/admin/*` route depends on `app/main.py::require_admin`: a bearer token from
`BCC_ADMIN_TOKEN`, compared in constant time. **Unset means disabled (503), not open**, and a token under 32
characters stops the service starting. `tests/test_admin_auth.py` walks the route table, so a new `/v1/admin/*`
route without the dependency fails the build. The three operational hooks that make the service sign and send chain
transactions or retry deliveries (`POST /v1/reputation/sync`, `/v1/bcc/anchor/flush`, `/v1/audit/spool/retry`) use the
same dependency and token. A second structural test requires every POST route except the two public agent-facing
ones (`/v1/bcc/intercept`, `/v1/bcc/verify_token`) to carry it, so a new ops hook cannot ship open.

### State is in-memory, single-process (accepted, not a bug)

`nonce_store.py`, `circuit_breaker.py`, and `scoring_loop.py`'s dispute
cooldown all hold process-local state. Fine for the current single-replica
dev/demo topology; a multi-replica deployment should move this to Redis
(already present in the broader docker-compose topology for
`integrity-oracle`).

## Integration contracts worth knowing before touching schema/chain code

- **Signature covers canonical JSON** (`json.dumps(fields, sort_keys=True,
  separators=(",", ":"), ensure_ascii=True)`) — must byte-for-byte match
  `integrity-sdk`/`integrity-cli`'s canonicalization (`app/canonical.py`).
- **DID → pubkey binding**: the commitment carries a signed
  `agent_public_key` (multibase); `canonical.py::public_key_from_commitment`
  checks `sha256(pubkey) == agent_id` before trusting it — this makes each
  commitment self-verifying with no external DID-resolution round-trip.
- **BAA check is keyed on `(coveredEntity, businessAssociate)`**, where
  `businessAssociate` is the agent's `SovereignAgent` contract address (not
  its EOA, not a pubkey derivation) — resolved via the oracle. `BAA_CONTRACT_NAME`
  must point at the deployed `SmartBAAFactory` (implements `isBAAActive`),
  not a per-pair `SmartBAA` escrow instance. See `app/baa.py`'s module
  docstring for the history of a since-fixed signature mismatch bug here.
- **Merkle leaf encoding**: `keccak256(abi.encodePacked(agent_id,
  intent_type, intended_state_hash, nonce, timestamp))`, sorted-pair parent
  hashing with odd-node duplication (OpenZeppelin convention) — must match
  `integrity-oracle`'s `merkle.rs` and `contracts`' `ActionAnchor.sol`
  bit-for-bit (`app/merkle.py`).
- **Healthcare-vertical intent types** (`EMR_WRITE`, `DISPENSE_MEDICATION`,
  `BILLING_SUBMISSION`, `SECURE_EMR_WRITE`, `CLINICAL_DATA_ACCESS`) are what
  trigger the on-chain BAA gate in `policies/bcc.rego` — there's no separate
  "vertical" field in the commitment schema.
- **Clinical agent allowlist is data-driven**: `policies/bcc.rego`'s
  `authorized_clinical_agents` unions a small static demo set with a runtime
  `data.clinical_allowlist.agents` document loaded alongside the policy
  (`opa run --server policies/ <data.json>`) — extend via that data document,
  not by editing the policy file.

Full reconciliation history/details (numbered list of every cross-package
ambiguity and how it was resolved) live in `README.md`'s "Integration
reconciliation" section — read it before changing `app/canonical.py`,
`app/baa.py`, `app/merkle.py`, or `policies/bcc.rego`.
