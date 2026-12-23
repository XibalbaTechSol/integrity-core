---
title: integrity-cli
created: 2026-07-07
updated: 2026-12-09
type: entity
tags: [sdk, identity]
confidence: high
source_files:
  - integrity-cli/integrity_cli/main.py
  - integrity-cli/integrity_cli/identity.py
  - integrity-cli/integrity_cli/wallet.py
  - integrity-cli/integrity_cli/chain.py
  - integrity-cli/integrity_cli/bcc.py
  - integrity-cli/integrity_cli/config.py
  - integrity-cli/integrity_cli/vault.py
  - integrity-cli/integrity_cli/hooks.py
  - integrity-sdk/integrity_sdk/hook_runner.py
  - integrity-cli/tests/test_chain.py
  - integrity-cli/tests/test_hooks.py
  - integrity-cli/integrity_cli/verify.py
  - integrity-cli/tests/test_verify.py
  - integrity-cli/tests/test_verify_decision_trace.py
  - integrity-cli/integrity_cli/output.py
  - integrity-cli/integrity_cli/policy_cmd.py
  - integrity-cli/integrity_cli/status_cmd.py
  - integrity-cli/integrity_cli/doctor_cmd.py
---

## Table of contents

- [Overview](#overview)

## Overview

Developer CLI (Python/Typer) — the human-driven counterpart to
[integrity-sdk](integrity-sdk.md), carrying its own copy of the identity/wallet/
chain logic (no sibling-import) but kept wire-compatible byte-for-byte.

**Registration v3 command tree (2026-11-15; hard renames, no aliases).** `register`
(was `agent register`; off-chain, gas-free), `status` (folds `agent show`/`agent ais`),
`doctor`, `identity new/show/list` (was `identity keygen`), `gate check` (was
`agent intercept`), `receipts verify` (was top-level `verify`; `--json-output` →
`--json`), `handle` (was `xns`; `handle available` checks both namespaces), and a
read-only `policy` group (`compile/map/check/prove/diff`,
`publish --print-tx`, which prints `setGraphRoot` and never signs). Every v3 command
takes `--json` (one document tagged `integrity.cli.<group>.<cmd>.v1`) and shares one
exit-code table: 0 ok, 1 no, 2 usage, 3 unverified/unreachable, 4 revert. `--network
local|base-sepolia` sets RPC/deployments/Oracle together (flag > env > profile > config
file > default). The CLI's deploy/XNS/domain chain helpers are now re-exports of
`integrity_sdk.chain` (one chain layer), and PR 3.4 deleted the CLI's seven-primitives
registration path (`vault sync` keeps `anchor_root`). `status` and `doctor` read the v3
`AgentRegistry` from `singletons.AgentRegistry`. The sections below are the history and still
use the old command names.

Before v3, `integrity agent register` ran the **real self-sovereign on-chain sequence** —
fund the agent's own EVM wallet → mint testnet $ITK → deploy `SovereignAgent` +
`StateAnchor` → grant anchor role via `execute` →
`AgentPrimitivesFactory.registerPrimitives` → POST to the oracle. It is a
multi-transaction, multi-second command, not a single HTTP POST (removed in registration v3
PR 3.4; `register` is now a single gasless Oracle call). See
[agent primitives](../concepts/agent-primitives.md).

Other commands: `identity keygen/show` (Ed25519 [DID](../concepts/did.md), full
`sha256(pubkey)` fingerprint), `agent show/ais` (oracle lookups), and
`agent intercept --covered-entity` (build a signed [BCC commitment](../concepts/bcc.md)
and POST it to the policy gate; exit 1 on a policy rejection, so it's scriptable).

**`vault` command group, added 2026-07-30** (`sync`), bridging the CLI with the
Trust Vault primitive-level persistent memory architecture (mirrors `integrity_sdk/memory.py`).
Allows local tools to directly parse session facts (e.g. from `transcript.jsonl`) into the
`MemoryBackend` (default: `JSONLBackend`), calculate a new cryptographic state root, and
anchor it on-chain to the agent's `StateAnchor` contract.

**`xns` command group, added 2026-07-11** (`register`/`resolve`/`primary-handle`/
`set-primary`/`release`), covering the new [XibalbaNameService](contracts.md)
contract. All three writes route through `SovereignAgent.execute` — calling
XNS directly with the controller EOA as signer makes `msg.sender` the wrong
address (`XibalbaAgentRegistry.isRegisteredAgent` only recognizes the
`SovereignAgent` *contract* address), a real bug an early version of this
work shipped and only caught via the real anvil end-to-end test in
`test_chain.py`, not the Solidity-side unit tests (which correctly `vm.prank`
the `SovereignAgent` address directly and so never exercised the CLI's own
calling convention). `register`/`set-primary`/`release` resolve the caller's
own `SovereignAgent` address via a `GET /v1/agent/{did}` oracle lookup first
(that mapping isn't persisted locally by `agent register`). **Superseded as the
primary handle system as of 2026-09-26** (PRODUCTION_GAPS.md #71): these five
subcommands still operate the on-chain `XibalbaNameService` singleton, now
scoped to optional alias listing rather than an agent's primary identity —
see the two new subcommands below for the actual primary path.

**`xns available`/`xns claim`, added 2026-09-26**, cover the new Oracle-local
`xns_handles` directory (see [integrity-oracle](integrity-oracle.md)'s "XNS
handle directory" section) — no chain write, no gas, no wallet required.
`agent_register` also gained a mandatory `--handle` option (auto-derived from
`--alias` when omitted), validated client-side by
`_validate_xns_handle_format()` before the oracle POST, since registration
now claims a handle transactionally alongside primitive registration.

Security: no insecure default auth token (the old prototype's `"mock_demo_token"`
is gone); placeholder tokens are refused outside `ENVIRONMENT=local`.

**57 tests** (`pytest`, incl. 1 opt-in `ORACLE_E2E` test): CliRunner + httpx-mock unit
tests, a real anvil integration test (`test_chain.py`) that spins up a live
chain, runs the real `Deploy.s.sol`, and exercises the CLI's on-chain code
for real — including, as of 2026-07-11, the new `xns` commands and a
negative test proving `isRegisteredAgent` rejects a real-but-unindexed
`SovereignAgent` — plus `test_register_oracle_e2e.py` (opt-in via
`ORACLE_E2E=1`, see below).

**Resolved gap (found 2026-07-09, fixed 2026-07-09):** `main.py`'s
`agent register` command hand-builds its own oracle POST body (it does not
call `integrity_sdk.registration.register_agent`, per this page's "carrying
its own copy" note above) — it used to send `{"agent_id": agent_did, "alias",
"description", "did_document": doc, "primitives": registration.to_dict()}`,
the exact same schema drift `integrity-sdk/integrity_sdk/registration.py` had
until 2026-07-09 (see [integrity-sdk](integrity-sdk.md)'s fix note and
`docs/INTERFACE_CONTRACT.md` §6.3's documented real schema): missing the
required `did` field (sent as `agent_id` instead) and never sending
`eth_address_hex`/`ed25519_pubkey_hex`, so `integrity agent register` without
`--skip-oracle` 422/400'd against a real oracle the same way the SDK used to.
Fixed the same day by rewriting the payload in `main.py`'s `agent_register` to
send `{"did", "did_document", "primitives": {the 7 real fields, built
explicitly rather than via `registration.to_dict()}, "ed25519_pubkey_hex":
"0x"+private_key.public_key().public_bytes_raw().hex(), "eth_address_hex":
evm_account.address, "alias", "description"}` — `alias`/`description` are
kept as CLI-only metadata the oracle's struct has no `deny_unknown_fields`
for, so it silently ignores them, same reasoning `integrity-sdk` used.
Verified for real against a live local `cargo run` oracle (fresh anvil +
`Deploy.s.sol`/`DeployMarkets.s.sol`, ephemeral Postgres/Redis via Docker):
`integrity agent register --alias verify-cli-bot ...` (no `--skip-oracle`)
printed "Oracle accepted the registration", and a real `GET /v1/agent/{did}`
on that same oracle returned `has_ed25519_key: true, has_eth_address: true`
with matching primitives, and the DID appeared in a real `GET /v1/agents`.
New regression test `integrity-cli/tests/test_register_oracle_e2e.py` (opt-in
via `ORACLE_E2E=1`, same gate name `integrity-oracle/backend/tests/e2e.rs`
and `integrity-sdk/tests/test_registration_oracle_e2e.py` use, mirroring that
SDK test's `oracle_backend` fixture pattern — ephemeral Docker Postgres/Redis
+ real `cargo run`) drives the CLI's actual `agent register` Typer command via
`CliRunner`, asserts success, and independently re-confirms via real
`GET /v1/agent/{did}` + `GET /v1/agents` calls. Ran green standalone
(`ORACLE_E2E=1 uv run pytest tests/test_register_oracle_e2e.py`) and as part
of the full suite (skipped when `ORACLE_E2E` unset, as designed).

**`hooks install`/`hooks uninstall`, added 2026-10-05 (B3)**: installs
marker-tagged (`# integrity-hooks:v1`, carried in the command string itself,
not a side-car manifest) PreToolUse/PostToolUse hook entries into a harness's
`settings.json`, plus a public `agent.did.json` in the harness root with the
private key stored outside it (`integrity_sdk.did`'s harness-root layout).
This is the one command in this package that imports `integrity_sdk` (`did`, and for
`--gate shield` `hook_runner.default_shield_socket_path`; neither loads the connector stack) --
a deliberate, owner-approved exception to the "no sibling dependency" rule
the rest of this file documents, because this command's whole job is to
install the SDK's own identity layout (see `hooks.py`'s module docstring for
the full rationale). Installed hooks invoke
`python -m integrity_sdk.hook_runner` out-of-process (`--gate bcc`: a real
signed BCC commitment POSTed to `bcc_middleware`; `--gate shield`: a digest of the
tool input sent to Shield's local gate daemon over a Unix socket — accepted since
2026-10-06, and install then **reports whether a daemon is actually listening** and
which DID to register with it, because the runner fails open when the daemon is
unreachable and an unserved hook enforces nothing; `--memory cortex`: a redacted event POSTed to Cortex's
`/api/otel/batch`). Idempotent (reinstall leaves `settings.json` JSON-equal);
uninstall removes exactly the marked entries and never touches the DID file
or key. 22 new tests across both packages (`integrity-sdk/tests/unit/test_hook_runner.py`,
`integrity-cli/tests/test_hooks.py`).

**`integrity verify --decision-trace/--trace-evidence`, added 2026-10-05 (B4)**: the
existing `verify` command (`main.py`, `verify.py` -- signature/chain/checkpoint/
inclusion/anchor, independently reimplemented with no SDK import per the convention
above) gained a second, explicitly SDK-backed path for B4's DecisionTrace evidence:
`integrity_sdk.core.verify_decision_trace_offline` checks parent links and
domain-separated Merkle inclusion, and any carried Jev advisory status is reported as
its own `advisory_status` field (`available`/`unavailable`/`rejected`/`not_present`)
that never fails the command by itself (C11: advisory, never authoritative). Also
fixed a bug this session's bcc_middleware change exposed: `--anchor-contract` used to
require the supplied root equal `StateAnchor.latestRoot()`, which only ever held for a
per-agent anchor -- now relies on `verifyLeaf`'s own `isAnchoredRoot` check, the real
guarantee, so it works correctly against B4's shared evidence anchor too.
`tests/test_verify_decision_trace.py` (5/5).

**Automatic XNS handle minting, 2026-12-22**: `register` no longer leaves an
agent unaddressable by name when `--handle` is omitted. It derives a handle
from `--name` (else the identity label), normalizes it to the Oracle's
`validate_xns_handle` rule (3-32 chars, leading lowercase letter), checks it
through `integrity_sdk.xns.check_handle_availability` (the Oracle's single
directory + on-chain answer), and tries numbered variants when taken. An
explicit `--handle` is used verbatim with no check; a failed availability
check degrades to the derived stem because the Oracle's insert is still
authoritative.

**Harness attribution and on-chain registration preflight, 2026-12-22**:
`identity new` accepts `--harness`/`--display-name`, and `register` accepts
`--harness`/`--name`; both are carried in the DID document sent to the Oracle
(§4.1 now documents them as optional attribution members), so a non-Claude
harness such as `opencode` is attributed at registration rather than only in a
harness-root `agent.did.json`. Explicit flags win over stored attribution
without rewriting it. `register --onchain` now refuses a v2 subject identity
explicitly instead of silently dropping the flag, and a node's raw
"insufficient funds" error becomes an `UNFUNDED_GUARDIAN` message naming the
guardian address, the RPC and the keystore to fund. `integrity memory add/search`
accepts a v1 key identity's `agent.did.json` as well as a v2 subject document:
the engine derives the `self` namespace from the principal's subject string,
and a `did:integrity:<fingerprint>` key DID is a valid subject.
**`integrity wallet inventory`, 2026-12-22**: read-only, password-free map
of every EVM keystore address. Scans `$INTEGRITY_WALLET_HOME` (default
`~/.integrity/wallet`) plus the legacy flat `~/.integrity-cli/identity`
store, groups copies by the keystore's public `address` field (one key under
several labels is one row), lists password files by name only, and flags
addresses held by exactly one keystore. It never reads key material or
password contents.
**`identity from-mnemonic`, 2026-12-22**: derives one Ed25519 DID identity
and one EVM wallet keystore from a single BIP39 mnemonic, read from a hidden
prompt and never taken as an argument. Ed25519 uses SLIP-0010 at
`m/44'/0'/0'/0'` (verified against the spec's test vectors); the EVM account
uses BIP44 `m/44'/60'/0'/0/<index>`. One backup, two keys kept in two trust
domains. Requires `INTEGRITY_WALLET_PASSWORD`, and refuses an existing
identity or wallet without `--force`.

Related: [integrity-sdk](integrity-sdk.md),
[agent primitives](../concepts/agent-primitives.md),
[BCC](../concepts/bcc.md), [DID](../concepts/did.md).
