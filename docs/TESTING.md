# Integrity Protocol — Testing Strategy

> How every package in this monorepo is tested, and how the layers fit
> together. See `AGENTS.md` §6 for the loop this feeds into
> (continuous test-coverage discipline, including when to fan work out to
> parallel background agents) and `docs/INTERFACE_CONTRACT.md` for the
> schemas/ports each layer talks to.

## The test pyramid

```
                    ┌─────────────────────────────┐
                    │   Playwright E2E (browser)   │  integrity-dashboard/e2e/
                    │   real backends, real chain  │  make test-e2e
                    └─────────────────────────────┘
   ┌──────────────────────────────────────────────────────────┐
   │  Package suites + dashboard build/lint validation          │  make test
   │  forge / nargo / cargo / pytest / OPA / TypeScript/ESLint  │
   └──────────────────────────────────────────────────────────┘
```

**Ground rule that applies at every layer**: no silent mocks. A test either
exercises real code against a real dependency (real anvil, real Postgres,
real OPA server, real `bb prove`/`verify`), or it identifies an intentionally
isolated test seam explicitly. Nothing pretends a stubbed dependency is real.

**Validation target:** for live-stack or deployed-behavior validation, use the
deployed/cloud version first. Package unit suites and explicitly undeployed
local changes may run locally. Use localhost only when the component has no
deployed/cloud version, the deployed host is unavailable, or the target is an
undeployed change; state the target and fallback reason in the validation
report. A localhost pass does not prove the deployed service behaves the same.

## Layer 1 — per-package unit/integration tests

Run via `make test` from the repo root, or per-package directly. The dashboard
currently has no Vitest/component-test layer; its local root-target check is
build + lint, while browser behavior is covered separately by Playwright. The
hosted dashboard job additionally runs the Python demo harness's pytest suite.

| Package | Runner | What's real |
|---|---|---|
| `contracts/` | `forge test` | Real EVM (Foundry's local VM); 209 tests passed on 2026-08-17 |
| `integrity-zkp/` | `nargo test` | Real Noir circuit compilation |
| `integrity-oracle/` | `cargo test` | Workspace tests; the opt-in `ORACLE_E2E=1` path adds anvil, deployment, SDK registration, Postgres, Redis, and HTTP |
| `integrity-sdk/` | `uv run pytest` | Chain-touching tests use a real local anvil and real deployment scripts |
| `integrity-cli/` | `uv run pytest` | Includes real local-chain coverage |
| `bcc_middleware/` | local root: `uv run pytest`; hosted CI also runs `opa test policies/ -v` | Middleware tests locally; hosted Continuous Integration adds the real OPA policy suite |
| `integrity-userapi/` | `uv run pytest` | Uses Postgres rather than an in-memory substitute |
| `integrity-dashboard/` | local root: `npm run build && npm run lint`; hosted CI also runs `cd demo && uv run pytest` | TypeScript/Vite production build and ESLint validation locally; hosted Continuous Integration adds Python demo-harness regressions; no frontend component/unit test script exists |

GitHub Actions runs these package jobs for pushes and pull requests to `main`.
The opt-in full-stack Oracle test and Playwright layer are not hosted-CI jobs.

## Layer 2 — Playwright E2E (`integrity-dashboard/e2e/`)

The browser layer: a real Chromium browser driving the real
`integrity-dashboard` app, which talks to a real running backend stack — not
`msw`, not any mock. This is what proves the pieces work *together*
through the actual UI, which no per-package suite (each testing its own
package in isolation) can prove on its own.

**No `global-setup.ts`/`global-teardown.ts` exists in this repo** — an
earlier version of this doc described one in detail; it was aspirational,
not real (confirmed by reading `integrity-dashboard/playwright.config.ts`
and `ls integrity-dashboard/e2e/`, corrected 2026-08-13). What actually
exists: `playwright.config.ts`'s `webServer` boots `npm run dev -- --port
5189` and waits for it — nothing else. The real backend stack (chain,
oracle, bcc_middleware, userapi, and — for `/memory` specifically —
`super-cortex`'s separate server) must be started manually,
first, by whoever runs the suite. Every spec is written to degrade to a
real, honest empty state rather than assert fabricated data when a given
piece of that stack has no seeded activity yet — this is *by design*, not
a fallback for a broken setup step.

**To run the full suite against real data:**

```bash
make chain      # local anvil + genesis deploy -> deployments.local.json
# docker-compose (the standalone hyphenated binary) is not installed in every
# environment; `docker compose` (the plugin) is the more portable invocation —
# both should work if available.
docker compose up --build postgres redis opa oracle-backend bcc-middleware userapi-postgres userapi
# Note: docker-compose.yml's `mvp` service (../integrity-mvp) and `shield`
# service (../xibalba-shield) reference sibling repos that may not exist on
# disk — target services explicitly by name (as above) rather than running
# a bare `docker compose up --build`, which tries to build every service.
cd integrity-dashboard && npx playwright test
```

For specs touching `/memory`, additionally run the Super-Cortex server
(a separate repo, not started by any of the above; formerly
`xibalba-cortex`, whose `local_api.py` entry point is retired):

```bash
cd super-cortex && uv run super-cortex-server
```

`super-cortex-server` serves the MCP stdio transport by default; for the
HTTP/engine backend and its configuration, follow the super-cortex README
(and its `docs/ENGINE.md`). Point any profile/home directory at a
throwaway location, not a real Hermes profile — Super-Cortex's own
background session-capture means even a freshly created store may not
reliably stay at zero records, so `/memory` specs should assert real,
non-fabricated counts (e.g. `/^\d+ memories$/`), not a literal `0`.

**Local network only — never live Base Sepolia** for the *oracle-backed*
data path (`RPC_URL` pointed at local anvil). Note this is a stack-config
choice, not something every dashboard component obeys uniformly: a few
components (`StakingPanel`, `CreditPanel`, `PrivacyPanel`, `TokenWallet`,
`ActuarialHub`, all of `HealthPage`'s BAA/EHR-gate/quarantine reads) do
direct `ethers.JsonRpcProvider` reads against addresses hardcoded from the
committed `integrity-dashboard/src/deployments.baseSepolia.json` — those
*always* target real Base Sepolia regardless of local chain config, so an
agent registered only on a local chain will show real, honest empty states
on exactly those panels. See
`docs/archive/2026-12/wiki/entities/integrity-dashboard.md` (archived;
the dashboard now lives in `integrity-console`) for the full per-page
breakdown.

**Run it**: `make test-e2e` from the repo root (equivalent to `cd
integrity-dashboard && npx playwright test`, but does **not** stand up the
backend stack above first — see the manual steps). Requires `anvil`/`forge`
on `PATH`, `cargo`, Docker, and the `integrity-sdk` `uv` venv already synced
(`cd integrity-sdk && uv sync --extra connector`) — same toolchain the rest of this repo
already assumes, nothing E2E-specific to install beyond `npx playwright
install chromium` once.

**Convention for new specs**: one spec file per route
(`integrity-dashboard/e2e/<page>.spec.ts`), covering the honest empty state
*and* the real-data state for every panel where both are reachable, ending
in a full-page screenshot — reviewed visually before the page is considered
done, since a test can pass while a layout is visibly broken (this caught
real bugs; see `docs/archive/2026-12/wiki/entities/integrity-dashboard.md`). Cover real
negative paths too, not just happy paths (a low-AIS agent's market-entry
control is genuinely disabled by a real on-chain check, a wrong-password
login genuinely surfaces a real 401, a resolved market's payout genuinely
reflects an on-chain balance change) — a spec that only exercises the happy
path proves less than it looks like it does.

## Hosted CI boundary

`.github/workflows/ci.yml` runs contracts, ZKP, Oracle, SDK, CLI, middleware,
user API, and dashboard build/lint jobs on pushes and pull requests to `main`.
It deliberately excludes Playwright because the browser suite needs a separately
booted real stack, and it excludes live Base Sepolia demo activity. Local
`make test-e2e` therefore remains a distinct, manually prepared verification gate.
