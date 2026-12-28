.PHONY: help setup chain chain-reset up up-local down test check lint sync-abis check-deploy check-pins

setup: ## Install every package's dependencies
	cd contracts && npm install
	cd integrity-oracle && cargo build
	cd integrity-sdk && uv sync --extra connector
	cd integrity-cli && uv sync
	cd bcc_middleware && uv sync

chain: ## Start local anvil + deploy genesis contracts
	touch deployments.local.json
	@# Load existing state if present so registered agents survive restarts.
	@# On first run .anvil-state.json doesn't exist — no --load-state flag.
	@# On subsequent runs the saved state is restored and contracts are already
	@# deployed at their original addresses, so the forge script is skipped.
	@if [ -f .anvil-state.json ]; then \
		echo "Restoring Anvil state from .anvil-state.json..."; \
		cd contracts && anvil --host 0.0.0.0 \
			--load-state ../.anvil-state.json \
			--dump-state ../.anvil-state.json & \
		sleep 2; \
		echo "Chain restored — contracts and registered agents intact."; \
	else \
		echo "No saved state found — fresh chain + genesis deploy..."; \
		cd contracts && anvil --host 0.0.0.0 \
			--dump-state ../.anvil-state.json & \
		sleep 2; \
		cd contracts && FUNDER_PRIVATE_KEY=0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80 \
			forge script script/Deploy.s.sol --rpc-url http://localhost:8545 --broadcast; \
	fi

# Wipe saved Anvil state and force a clean genesis deploy on the next `make chain`.
# Use this when you've changed contracts and need fresh addresses.
chain-reset: ## Wipe local anvil state (next `make chain` does a full genesis deploy)
	@echo "Removing .anvil-state.json — next 'make chain' will do a full genesis deploy."
	rm -f .anvil-state.json
	rm -f deployments.local.json

# Extracts {abi, bytecode} for the 3 contracts integrity-sdk's chain.py needs to deploy
# directly (SovereignAgent, StateAnchor) or call (AgentPrimitivesFactory) out of forge's
# build artifacts in contracts/out/, trimmed to just what a Python caller needs — not a
# runtime cross-package filesystem dependency, a deliberate one-way sync step run after
# any contract interface change.
sync-abis: ## Extract ABIs/bytecode from forge artifacts for the SDK
	cd contracts && forge build
	python3 scripts/sync_abis.py

# Is the running stack actually built from the code in this tree? On 2026-07-30 the
# oracle image was three minutes older than the commit adding the Verification Ladder
# ceiling, so a live security control was documented, tested, committed — and not
# running, with every other signal saying it was. Never let that be invisible again.
check-deploy: ## Verify the running stack was built from this tree
	python3 scripts/check_deploy_freshness.py

# Default target network is Base Sepolia (see root .env) — the stack runs against the real
# deployed protocol so testnet inconsistencies surface before mainnet.
# `--build` makes drift impossible for services started here; the post-check catches
# anything already running that this invocation did not rebuild.
# Content-hash args, one per service (scripts/service_content_hash.py, PRODUCTION_GAPS.md
# §22) — baked into each image as a LABEL so check-deploy can compare exact source content
# instead of an mtime approximation.
ORACLE_SOURCE_HASH := $(shell python3 scripts/service_content_hash.py oracle-backend)
BCC_MIDDLEWARE_SOURCE_HASH := $(shell python3 scripts/service_content_hash.py bcc-middleware)
export ORACLE_SOURCE_HASH BCC_MIDDLEWARE_SOURCE_HASH

up: ## Start the docker-compose stack (Base Sepolia default)
	docker-compose up --build
	@python3 scripts/check_deploy_freshness.py --warn-only || true

# Local-anvil escape hatch. Anvil is no longer the default: agents registered locally do
# not exist on Base Sepolia, so XNS/governance/primitive reads fail against a local chain
# and the dashboard degrades to unnamed agents. Run `make chain` first.
up-local: ## Start the stack against local anvil (run `make chain` first)
	RPC_URL=http://localhost:8545 \
	CHAIN_ID=31337 \
	DOCKER_RPC_URL=http://host.docker.internal:8545 \
	DOCKER_DEPLOYMENTS_FILE=/deployments.local.json \
	docker-compose up --build

down: ## Stop the docker-compose stack
	docker-compose down

# Each suite's outcome is recorded to .integrity-test-status (gitignored), which the
# post-commit Trust Vault hook hashes into the next commit's leaf. Without it every anchored
# leaf says "unverified" — honest, but it means the anchored history records that work
# happened, never that it was sound.
#
# $(CURDIR), not a bare relative path — and `{ ...; false; }` on the failure branch.
# Both are load-bearing; the previous form was
#
#     cd pkg && uv run python -m pytest && cd .. && $(TEST_STATUS) pkg pass || $(TEST_STATUS) pkg fail
#
# which had two compounding bugs (found 2026-07-31 by actually running a failing suite):
#
#  1. When pytest failed, `&&` short-circuited so `cd ..` never ran, and the `||` branch
#     tried to exec `scripts/record_test_status.py` from *inside* the package directory,
#     where it does not exist. So a FAILURE WAS NEVER RECORDABLE — the mechanism that
#     feeds test outcomes into the anchored evidence chain could only ever write `pass`.
#     That is the worst possible failure direction for an evidence system, and it is a
#     contributing cause of audit finding F5 (every leaf `unverified`).
#  2. That crash then aborted `make test` at the first failing package, so the packages
#     after it never ran at all — one bcc_middleware failure silently skipped every later
#     suite, while looking like a single ordinary failure.
#
# Each suite branch records pass or fail and returns success so the remaining suites still run.
# The finalizer derives the aggregate result and returns nonzero after all expected outcomes have
# been persisted; recorder/instrumentation errors still stop immediately.
TEST_RUN_ID := $(shell python3 -c 'import uuid; print(uuid.uuid4())')
TEST_STATUS := uv run --project $(CURDIR)/integrity-sdk python $(CURDIR)/scripts/record_test_status.py --run-id $(TEST_RUN_ID)

test: ## Run all five package suites (contracts, oracle, sdk, cli, bcc)
	$(TEST_STATUS) --begin contracts oracle sdk cli bcc
	@if cd contracts && forge test; then $(TEST_STATUS) contracts pass; else $(TEST_STATUS) contracts fail; fi
	@if cd integrity-oracle && cargo test; then $(TEST_STATUS) oracle pass; else $(TEST_STATUS) oracle fail; fi
	@if cd integrity-sdk && uv run python -m pytest; then $(TEST_STATUS) sdk pass; else $(TEST_STATUS) sdk fail; fi
	@if cd integrity-cli && uv run python -m pytest; then $(TEST_STATUS) cli pass; else $(TEST_STATUS) cli fail; fi
	@if cd bcc_middleware && uv run python -m pytest; then $(TEST_STATUS) bcc pass; else $(TEST_STATUS) bcc fail; fi
	$(TEST_STATUS) --finalize

# The dashboard, its Playwright e2e suite (`test-e2e`), userapi and the demo scenario engine
# (`demo`) moved to github.com/XibalbaTechSol/integrity-console (docs/EXECUTION_PLAN.md A1).

help: ## Show available targets
	@grep -E '^[a-zA-Z0-9-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-14s %s\n", $$1, $$2}'

lint: ## Documentation lint (wiki linter + TOC) + Ruff code lint (uvx; no root env in this repo)
	python3 scripts/wiki_linter.py
	python3 scripts/wiki_toc.py --check
	uvx ruff@0.17.6 check .

check: test lint ## All package suites + documentation checks (CI-equivalent local gate)

check-pins: ## Verify shared dependency pins agree across this repo
	python3 scripts/check_pins.py
