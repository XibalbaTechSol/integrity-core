"""
Agent-side on-chain client: funding, direct contract deployment, and
primitive registration against the Integrity Protocol contracts.

This is the agent's own equivalent of what `bcc_middleware/app/chain.py` +
`anchor.py` already do for the *middleware's* signer — real web3.py
transactions against whatever EVM node `RPC_URL` points at, no mocked
transport. The difference is whose key signs: bcc_middleware signs as the
protocol's own anchor/oracle signer; every function below (except
`fund_agent_wallet`/`mint_testnet_itk`, which are explicitly the funder
wallet's actions) signs as the *agent's own* wallet (see wallet.py) — that
distinction is the entire point of the self-sovereign registration model
documented in docs/INTERFACE_CONTRACT.md's "Agent Primitives" section: an
agent's identity/anchor contracts are deployed by a transaction the agent
itself signed, not one the protocol signed on its behalf.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

from eth_account.signers.local import LocalAccount
from eth_utils import keccak
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import BadFunctionCallOutput, ContractCustomError

_ABIS_DIR = Path(__file__).resolve().parent / "abis"


def gas_log_path() -> Path:
    """Where transaction gas records are appended (one JSON object per line).

    ``INTEGRITY_GAS_LOG`` overrides it; the default is ``~/.integrity/gas_usage.jsonl``,
    the SDK's existing per-user state root. It used to be the bare relative path
    ``gas_usage.jsonl``, so every working directory a tool ran from grew its own copy --
    four of them ended up committed to the repo. ``scripts/gas_optimizer.py`` reads the
    same location.
    """
    override = os.environ.get("INTEGRITY_GAS_LOG", "").strip()
    return Path(override).expanduser() if override else Path.home() / ".integrity" / "gas_usage.jsonl"


@lru_cache(maxsize=8)
def get_w3(rpc_url: str) -> Web3:
    """Cached per rpc_url, same rationale as bcc_middleware's `get_w3`: this
    gets called repeatedly across one registration sequence's several
    transactions, and there's no reason to reopen the HTTP provider each time."""
    from .transport_security import validate_endpoint_url

    # RPC provider keys may ride in the path/query by provider design; plaintext
    # to a public host is still refused (it would publish the key and the calls).
    validate_endpoint_url(rpc_url, name="RPC_URL", allow_sensitive_query=True)
    return Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 30}))


@lru_cache(maxsize=8)
def _load_artifact(contract_name: str) -> dict:
    """Loads the trimmed {abi, bytecode} JSON synced from contracts/out/ via
    `make sync-abis` (see scripts/sync_abis.py) — never reads contracts/out/
    directly, so this package stays usable without a Foundry toolchain present."""
    path = _ABIS_DIR / f"{contract_name}.json"
    if not path.exists():
        raise FileNotFoundError(
            f"No synced ABI for {contract_name!r} at {path}. Run `make sync-abis` "
            f"from the repo root after building contracts/."
        )
    return json.loads(path.read_text())


def _contract(w3: Web3, contract_name: str, address: Optional[str] = None) -> Contract:
    artifact = _load_artifact(contract_name)
    if address is not None:
        return w3.eth.contract(address=Web3.to_checksum_address(address), abi=artifact["abi"])
    return w3.eth.contract(abi=artifact["abi"], bytecode=artifact["bytecode"])


class DeploymentsFileMissing(RuntimeError):
    pass


def load_deployments(path: str) -> dict:
    """
    Reads the genesis deployments file written by `contracts/script/Deploy.s.sol`
    (see docs/INTERFACE_CONTRACT.md §6 for the exact nested shape —
    `singletons` / `cloneTemplates` / `protocolAddresses` / `domains`).

    Deliberately raises rather than returning `{}` on a missing file (unlike
    bcc_middleware's best-effort `Settings.load_deployments`): every caller
    of this function is about to sign and broadcast a real transaction that
    needs a real address from this file, so silently proceeding with an
    empty dict would just produce a much more confusing `KeyError` several
    lines later instead of a clear one here.
    """
    p = Path(path)
    if not p.exists():
        raise DeploymentsFileMissing(
            f"{path} does not exist — run `forge script script/Deploy.s.sol "
            f"--broadcast` (see contracts/README.md) before registering any agent."
        )
    return json.loads(p.read_text())


import json
from datetime import datetime

def _wait(w3: Web3, tx_hash: bytes, *, action: str):
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
    if receipt.status != 1:
        raise RuntimeError(f"{action} transaction reverted (tx {tx_hash.hex()})")
    
    # Collect valuable gas data
    try:
        gas_used = receipt.gasUsed
        gas_price = receipt.effectiveGasPrice
        cost_wei = gas_used * gas_price
        
        log_entry = {
            "timestamp": datetime.now().isoformat(),
            "action": action,
            "tx_hash": tx_hash.hex(),
            "gas_used": gas_used,
            "gas_price": gas_price,
            "cost_wei": cost_wei,
            "status": "success"
        }
        log_path = gas_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a") as f:
            f.write(json.dumps(log_entry) + "\n")
    except Exception as e:
        print(f"Warning: failed to log gas usage: {e}")
        
    return receipt


import time


def _send_signed(w3: Web3, signer: LocalAccount, build_tx, *, action: str, max_attempts: int = 3):
    """
    Fetches a fresh "pending" nonce, builds/signs/sends, and waits for the receipt —
    the shape every function below repeats. Retries once or twice, with a short
    backoff and a fresh nonce fetch, on either a "nonce too low" or an
    "insufficient funds" rejection.

    Both are the same underlying failure mode against a load-balanced RPC: a
    transaction this same process just had `_wait` confirm as mined (a nonce bump
    for the sender, or a balance credit for a just-funded recipient) can still be
    invisible to whichever backend node answers the *next* request a moment later
    — either `eth_getTransactionCount("pending")` (stale nonce) or the balance
    check `send_raw_transaction` does internally (stale "insufficient funds", seen
    right after `fund_agent_wallet` confirmed and the freshly-funded address's own
    next send got rejected against a lagging view). Neither costs gas: a rejection
    at submission never enters any mempool. A genuinely-out-of-funds condition
    just keeps failing across every retry and correctly raises after
    `max_attempts` — this doesn't mask a real shortfall, only the transient case.
    A short sleep gives the backend pool a chance to converge; any other error
    still raises immediately without retrying.

    `build_tx(nonce)` returns the unsigned tx dict for that nonce — callers close
    over everything else (contract call, `from`, `chainId`, ...). Returns
    `(receipt, tx_hash)`.
    """
    last_exc: Exception | None = None
    for attempt in range(max_attempts):
        nonce = w3.eth.get_transaction_count(signer.address, "pending")
        tx = build_tx(nonce)
        # eth_estimateGas is exact (Anvil adds no buffer). A tx whose cost depends on
        # block state at inclusion — e.g. StateAnchor.anchorRoot's `latestTimestamp =
        # block.timestamp` SSTORE, a no-op when estimated in the same second as the
        # prior block but a real write once mined a second later — then runs out of
        # gas (status=0, gasUsed == gas). 25% headroom; unused gas is refunded.
        if "gas" in tx:
            tx["gas"] = int(tx["gas"] * 1.25)
        signed = signer.sign_transaction(tx)
        try:
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
        except Exception as exc:  # noqa: BLE001 — inspected below, re-raised if not this case
            transient = "nonce too low" in str(exc) or "insufficient funds" in str(exc)
            if transient and attempt < max_attempts - 1:
                last_exc = exc
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
        return _wait(w3, tx_hash, action=action), tx_hash
    raise last_exc  # pragma: no cover — unreachable, loop always returns or raises above


def _call_with_retry(fn, *, max_attempts: int = 4, initial_delay: float = 1.0):
    """
    Retries a read-only `.call()` a few times, with backoff, specifically for
    `BadFunctionCallOutput` (empty return data — "is contract deployed correctly and
    chain synced?"). Real, observed failure mode: a `.call()` against a contract this
    same process deployed and had `_wait` confirm as mined moments earlier can still
    return empty data if the RPC backend answering the read hasn't caught up yet —
    the same read-after-write lag `_send_signed` retries for nonces, just manifesting
    as a call instead of a stale nonce. Confirmed transient by direct reproduction:
    re-running the identical `.call()` seconds later (this file's own diagnosis
    process, not guessed) returned real data every time. Any other exception is not
    this case and is not retried.
    """
    delay = initial_delay
    for attempt in range(max_attempts):
        try:
            return fn()
        except BadFunctionCallOutput:
            if attempt == max_attempts - 1:
                raise
            time.sleep(delay)
            delay *= 1.5


def fund_agent_wallet(w3: Web3, funder: LocalAccount, agent_address: str, amount_wei: int, chain_id: int) -> str:
    """
    Sends `amount_wei` of native ETH from the protocol's funder wallet to a
    freshly-generated agent wallet, so that wallet can sign its own
    deployment transactions (§ "Wallet & funding flow" in the interface
    contract). This is the ONE step in the whole registration sequence
    signed by a key other than the agent's own — by construction, since a
    wallet with zero balance cannot pay for the transaction that would fund it.
    """
    gas_price = w3.eth.gas_price
    _, tx_hash = _send_signed(
        w3, funder,
        lambda nonce: {
            "from": funder.address,
            "to": Web3.to_checksum_address(agent_address),
            "value": amount_wei,
            "nonce": nonce,
            "chainId": chain_id,
            "gas": 21_000,
            "gasPrice": gas_price,
        },
        action="fund_agent_wallet",
    )
    return tx_hash.hex()


def mint_testnet_itk(
    w3: Web3, funder: LocalAccount, itk_address: str, agent_address: str, amount_wei: int, chain_id: int
) -> str:
    """
    Mints `amount_wei` of $ITK directly to a freshly-registered agent's
    wallet, so it has stake-ready collateral for `Slasher`/`SmartBAA`
    without a separate manual step during testing. Requires `funder` to hold
    `MINTER_ROLE` on `IntegrityToken` — true for the deploy script's default
    single-operator testnet setup (see contracts/script/Deploy.s.sol), NOT
    something to rely on in a production deployment where minting should be
    a deliberately separate, audited action, not an automatic side effect of
    registration. Testnet-only convenience — not part of the core
    registration invariants documented in the interface contract.
    """
    itk = _contract(w3, "IntegrityToken", address=itk_address)
    _, tx_hash = _send_signed(
        w3, funder,
        lambda nonce: itk.functions.mint(
            Web3.to_checksum_address(agent_address), amount_wei
        ).build_transaction({"from": funder.address, "nonce": nonce, "chainId": chain_id}),
        action="mint_testnet_itk",
    )
    return tx_hash.hex()


def mint_testnet_itk_from_treasury(
    w3: Web3,
    controller: LocalAccount,
    itk_address: str,
    treasury_sovereign_agent: str,
    recipient_address: str,
    amount_wei: int,
    chain_id: int,
) -> str:
    """
    Mints `amount_wei` of $ITK to `recipient_address` **through the liquidity agent's own
    SovereignAgent**, rather than from the protocol funder EOA.

    This is the "single source of ITK liquidity" path: the liquidity agent
    (`xibalba.integrity`, `SovereignAgent 0x360E2a56…` on Base Sepolia) holds `MINTER_ROLE`
    on `IntegrityToken`, so the mint call is routed `SovereignAgent.execute -> ITK.mint`,
    signed by that agent's controller. The resulting mint is attributable on-chain to the
    agent, not to an operator key — the same self-sovereign routing every other agent-owned
    state change in this codebase uses (see `grant_anchor_role`, `anchor_genesis_root`).

    `controller` must be the liquidity agent's controller wallet (it holds
    `DEFAULT_ADMIN_ROLE` on that SovereignAgent), NOT the recipient's.

    Testnet-only, exactly as `mint_testnet_itk` was: minting on a production deployment
    should be a deliberate, audited action, never an automatic side effect of registration.
    """
    itk = _contract(w3, "IntegrityToken", address=itk_address)
    mint_calldata = itk.functions.mint(
        Web3.to_checksum_address(recipient_address), amount_wei
    ).build_transaction({"gas": 0})["data"]

    sovereign_agent = _contract(w3, "SovereignAgent", address=treasury_sovereign_agent)
    _, tx_hash = _send_signed(
        w3, controller,
        lambda nonce: sovereign_agent.functions.execute(
            Web3.to_checksum_address(itk_address), 0, mint_calldata
        ).build_transaction({"from": controller.address, "nonce": nonce, "chainId": chain_id}),
        action="mint_testnet_itk_from_treasury",
    )
    return tx_hash.hex()


def approve_erc20(w3: Web3, owner: LocalAccount, token_address: str, spender: str, amount_wei: int, chain_id: int) -> str:
    """
    Generic ERC20 `approve`, signed by `owner`. Shared by every market/pool
    interaction that needs to let a spender contract pull ITK
    (`IntegrityMarket.enterPosition`, `A2ACapitalPool.allocate`) — kept here
    rather than duplicated per application module since it's not app-specific.
    """
    token = _contract(w3, "IntegrityToken", address=token_address)
    _, tx_hash = _send_signed(
        w3, owner,
        lambda nonce: token.functions.approve(
            Web3.to_checksum_address(spender), amount_wei
        ).build_transaction({"from": owner.address, "nonce": nonce, "chainId": chain_id}),
        action="approve_erc20",
    )
    return tx_hash.hex()


def deploy_sovereign_agent(
    w3: Web3, agent: LocalAccount, did: str, chain_id: int, factory_address: str
) -> str:
    """
    The agent's own wallet directly deploys its SovereignAgent identity
    contract — `controller_` is the agent's own address, so this one wallet
    is simultaneously the deployer (proving self-sovereign creation) and the
    ongoing controller (able to call `execute`/`rotateController` later).

    `factory_address` is the AgentPrimitivesFactory the agent registers through.
    It MUST be the real factory: `AgentPrimitivesFactory.registerCore` /
    `registerPrimitives` revert `FactoryMismatch` unless `sa.registry()` equals the
    calling factory, because the protocol-pinned trust gate resolves its
    references through `factory.registry().trustConfig()`. (The interface contract,
    §6.1, specifies `new SovereignAgent(did, controller, registry)`; the
    `oracle_` argument was dropped with the dead ORACLE_ROLE.) Returns the deployed contract's checksummed address.
    """
    factory = _contract(w3, "SovereignAgent")
    receipt, _ = _send_signed(
        w3, agent,
        lambda nonce: factory.constructor(
            did, agent.address, Web3.to_checksum_address(factory_address)
        ).build_transaction({"from": agent.address, "nonce": nonce, "chainId": chain_id}),
        action="deploy_sovereign_agent",
    )
    return receipt.contractAddress


def deploy_state_anchor(w3: Web3, agent: LocalAccount, sovereign_agent_address: str, chain_id: int) -> str:
    """
    The agent's own wallet directly deploys its StateAnchor instance, with
    `admin` set to the just-deployed SovereignAgent contract address (not
    the raw EOA) — per the protocol's call-routing convention, every
    subsequent state change on this StateAnchor (e.g. granting the oracle
    ANCHOR_ROLE, see `grant_anchor_role`) must be routed through
    `SovereignAgent.execute`.
    """
    factory = _contract(w3, "StateAnchor")
    receipt, _ = _send_signed(
        w3, agent,
        lambda nonce: factory.constructor(
            Web3.to_checksum_address(sovereign_agent_address)
        ).build_transaction({"from": agent.address, "nonce": nonce, "chainId": chain_id}),
        action="deploy_state_anchor",
    )
    return receipt.contractAddress


def approve_factory_bond(
    w3: Web3,
    agent: LocalAccount,
    sovereign_agent_address: str,
    itk_address: str,
    factory_address: str,
    amount: int,
    chain_id: int,
) -> str:
    """Routes an ERC20 approve through the SovereignAgent to authorize the Factory."""
    itk = _contract(w3, "IntegrityToken", address=itk_address)
    approve_calldata = itk.functions.approve(Web3.to_checksum_address(factory_address), amount).build_transaction(
        {"gas": 0}
    )["data"]

    sovereign_agent = _contract(w3, "SovereignAgent", address=sovereign_agent_address)
    _, tx_hash = _send_signed(
        w3, agent,
        lambda nonce: sovereign_agent.functions.execute(
            Web3.to_checksum_address(itk_address), 0, approve_calldata
        ).build_transaction({"from": agent.address, "nonce": nonce, "chainId": chain_id}),
        action="approve_factory_bond",
    )
    return tx_hash.hex()


def execute_via_agent(
    w3: Web3, controller: LocalAccount, sovereign_agent_address: str, target: str, calldata: bytes, chain_id: int
) -> dict:
    """
    Routes a call through `SovereignAgent(sovereign_agent_address).execute(target, 0,
    calldata)`, signed by `controller` (the agent's own wallet). Every
    application-layer contract that gates on agent identity
    (`agentRegistry.isRegisteredAgent(msg.sender)` /
    `agentRegistry.resolveAgent(msg.sender)`) resolves `msg.sender` against
    the SovereignAgent CONTRACT address, never the raw controller wallet --
    see XibalbaAgentRegistry.sol (`didHashOf` is keyed on
    `primitives.sovereignAgent`) and EHRGate.sol's identical convention. A
    direct call from the wallet to `MarketFactory`/`IntegrityMarket` would
    revert with `AgentNotRegistered`/`AgentNotRegistered` even for a fully
    registered agent, for exactly this reason -- this helper is what makes
    every agent-identity-gated call (Integrity Health) actually work
    end-to-end, mirroring `grant_anchor_role` below. Lives here, not in
    a single application module, since Integrity Health depends on it.
    """
    sovereign_agent = _contract(w3, "SovereignAgent", address=sovereign_agent_address)
    tx = sovereign_agent.functions.execute(Web3.to_checksum_address(target), 0, calldata).build_transaction(
        {
            "from": controller.address,
            "nonce": w3.eth.get_transaction_count(controller.address),
            "chainId": chain_id,
        }
    )
    signed = controller.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    return _wait(w3, tx_hash, action=f"execute_via_agent({target})")


def grant_anchor_role(
    w3: Web3,
    agent: LocalAccount,
    sovereign_agent_address: str,
    state_anchor_address: str,
    oracle_signer: str,
    chain_id: int,
) -> str:
    """
    Grants the protocol's oracle signer ANCHOR_ROLE on this agent's own
    StateAnchor, so the oracle can later submit Merkle roots on the agent's
    behalf (see the oracle's per-agent anchoring tradeoff, documented in
    docs/INTERFACE_CONTRACT.md §6.6-adjacent telemetry section). Routed
    through `SovereignAgent.execute` — StateAnchor's admin is the
    SovereignAgent contract, not this raw EOA, so a direct `grantRole` call
    from the EOA would revert.
    """
    state_anchor = _contract(w3, "StateAnchor", address=state_anchor_address)
    anchor_role = _call_with_retry(state_anchor.functions.ANCHOR_ROLE().call)
    grant_calldata = state_anchor.functions.grantRole(anchor_role, Web3.to_checksum_address(oracle_signer)).build_transaction(
        {"gas": 0}
    )["data"]

    sovereign_agent = _contract(w3, "SovereignAgent", address=sovereign_agent_address)
    _, tx_hash = _send_signed(
        w3, agent,
        lambda nonce: sovereign_agent.functions.execute(
            Web3.to_checksum_address(state_anchor_address), 0, grant_calldata
        ).build_transaction({"from": agent.address, "nonce": nonce, "chainId": chain_id}),
        action="grant_anchor_role",
    )
    return tx_hash.hex()


def set_execution_policy(w3: Web3, agent: LocalAccount, sovereign_agent_address: str, policy_address: str, chain_id: int) -> str:
    """Pins the agent's SovereignAgent to a specific ExecutionPolicy."""
    sovereign_agent = _contract(w3, "SovereignAgent", address=sovereign_agent_address)
    _, tx_hash = _send_signed(
        w3, agent,
        lambda nonce: sovereign_agent.functions.setExecutionPolicy(
            Web3.to_checksum_address(policy_address)
        ).build_transaction({"from": agent.address, "nonce": nonce, "chainId": chain_id}),
        action="set_execution_policy",
    )
    return tx_hash.hex()


def set_anchor_policy(w3: Web3, agent: LocalAccount, sovereign_agent_address: str, state_anchor_address: str, policy_address: str, chain_id: int) -> str:
    """Pins the agent's StateAnchor to a specific AnchorPolicy via SovereignAgent execute."""
    state_anchor = _contract(w3, "StateAnchor", address=state_anchor_address)
    set_calldata = state_anchor.functions.setAnchorPolicy(Web3.to_checksum_address(policy_address)).build_transaction(
        {"gas": 0}
    )["data"]

    sovereign_agent = _contract(w3, "SovereignAgent", address=sovereign_agent_address)
    _, tx_hash = _send_signed(
        w3, agent,
        lambda nonce: sovereign_agent.functions.execute(
            Web3.to_checksum_address(state_anchor_address), 0, set_calldata
        ).build_transaction({"from": agent.address, "nonce": nonce, "chainId": chain_id}),
        action="set_anchor_policy",
    )
    return tx_hash.hex()


def has_anchor_role(w3: Web3, state_anchor_address: str, oracle_signer: str) -> bool:
    """Read-only check for whether `grant_anchor_role` has already succeeded for this
    StateAnchor — lets a registration retry skip a redundant (if harmless, since OZ's
    `grantRole` is itself idempotent) transaction rather than assume it's needed."""
    state_anchor = _contract(w3, "StateAnchor", address=state_anchor_address)
    anchor_role = _call_with_retry(state_anchor.functions.ANCHOR_ROLE().call)
    return _call_with_retry(
        lambda: state_anchor.functions.hasRole(anchor_role, Web3.to_checksum_address(oracle_signer)).call()
    )


def itk_balance(w3: Web3, itk_address: str, holder_address: str) -> int:
    """Read-only ITK balance check — lets a registration retry skip re-minting (which,
    unlike `grantRole`, is NOT idempotent: calling `mint_testnet_itk` twice mints twice)."""
    itk = _contract(w3, "IntegrityToken", address=itk_address)
    return _call_with_retry(lambda: itk.functions.balanceOf(Web3.to_checksum_address(holder_address)).call())


def state_anchor_latest_root(w3: Web3, state_anchor_address: str) -> bytes:
    """Read-only `StateAnchor.latestRoot()` — a non-zero return means
    `anchor_genesis_root` (or a later real anchor) has already run for this agent. Used by
    a registration retry to skip re-anchoring, since re-running `anchorRoot` against a
    StateAnchor that already has a non-zero root is exactly the "never double-anchors a
    live agent" case `anchor_genesis_root`'s own docstring warns is unverified territory
    once a caller can reach this step more than once for the same DID."""
    state_anchor = _contract(w3, "StateAnchor", address=state_anchor_address)
    return _call_with_retry(state_anchor.functions.latestRoot().call)


#: Seed for the "initialized but empty Trust Vault" genesis root — see
#: docs/INTERFACE_CONTRACT.md §4.4a. Hashed, never hardcoded as a hex literal, so every
#: package that needs this value derives the same bytes from the same ASCII string.
GENESIS_VAULT_SEED = "integrity.trust-vault.genesis.v1"


def genesis_vault_root() -> bytes:
    """`keccak256("integrity.trust-vault.genesis.v1")` — the canonical non-zero root
    meaning "vault initialized, nothing in it yet" (spec v0.3 §4.1: an
    empty-but-initialized vault is valid at birth, but `anchorRoot` reverts on
    `bytes32(0)`, so "empty" needs a defined non-zero representation)."""
    return keccak(text=GENESIS_VAULT_SEED)


#: Typed result for an agent with no bound actor: nothing to anchor under, so no transaction
#: is sent and the vault stays local and verifiable off-chain (v2 graph deletion, owner
#: question 8b).
NO_ACTOR = "NO_ACTOR"

_ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


class AnchorConfigError(RuntimeError):
    """The deployments file lacks an address the anchoring path needs."""


@dataclass
class AnchorResult:
    status: str  # "anchored" | NO_ACTOR
    actor: Optional[str]
    tx_hash: Optional[str]
    root: bytes


def _singleton(deployments: dict, name: str) -> str:
    address = (deployments.get("singletons") or {}).get(name)
    if not address:
        raise AnchorConfigError(f"no singletons.{name} in the deployments file")
    return Web3.to_checksum_address(address)


def resolve_actor(w3: Web3, agent_registry_address: str, did: str) -> Optional[str]:
    """The `SovereignAgent` acting for `did`: `AgentRegistry.resolveDID(did).actor`, or None when
    no actor is bound (an off-chain-only agent, or a DID the registry has never seen)."""
    registry = _contract(w3, "AgentRegistry", address=agent_registry_address)
    record = _call_with_retry(registry.functions.resolveDID(did).call)
    actor = record[2]
    if not actor or actor.lower() == _ZERO_ADDRESS:
        return None
    return Web3.to_checksum_address(actor)


def actor_latest_root(w3: Web3, action_anchor_address: str, actor: str) -> bytes:
    """`ActionAnchor.latestRoot(actor)`: the actor's most recent anchored root, zero if none."""
    anchor = _contract(w3, "ActionAnchor", address=action_anchor_address)
    return _call_with_retry(anchor.functions.latestRoot(Web3.to_checksum_address(actor)).call)


def anchor_vault_root(
    w3: Web3,
    agent: LocalAccount,
    actor_address: str,
    action_anchor_address: str,
    chain_id: int,
    root: bytes,
) -> str:
    """
    Anchors a Trust Vault root on the shared `ActionAnchor`, routed through the actor's
    `SovereignAgent.execute`.

    `ActionAnchor` keys every root on `msg.sender`, so the route is what puts the root under the
    actor: called straight from the controller EOA, the root would land under the controller's
    address instead (spec v3 Part 5, "keyed by their actor"). `agent` is the actor's controller.
    See `integrity_sdk.vault` for how roots are computed.
    """
    action_anchor = _contract(w3, "ActionAnchor", address=action_anchor_address)
    anchor_calldata = action_anchor.functions.anchorRoot(root).build_transaction({"gas": 0})["data"]

    sovereign_agent = _contract(w3, "SovereignAgent", address=actor_address)
    _, tx_hash = _send_signed(
        w3, agent,
        lambda nonce: sovereign_agent.functions.execute(
            Web3.to_checksum_address(action_anchor_address), 0, anchor_calldata
        ).build_transaction({"from": agent.address, "nonce": nonce, "chainId": chain_id}),
        action="anchor_vault_root",
    )
    return tx_hash.hex()


def anchor_genesis_root(
    w3: Web3,
    agent: LocalAccount,
    actor_address: str,
    action_anchor_address: str,
    chain_id: int,
    root: Optional[bytes] = None,
) -> str:
    """
    Anchors the agent's genesis vault root under its actor (epoch 0 -> 1 on `ActionAnchor`).

    Spec v0.3 §7.2: the genesis root MUST be agent-authorized. Routing through the actor's
    `SovereignAgent.execute`, signed by its controller, is exactly that.

    Defaults to the empty-vault sentinel; pass `root` to anchor a real vault root when the
    agent already has entries at birth.
    """
    return anchor_vault_root(
        w3, agent, actor_address, action_anchor_address, chain_id, root or genesis_vault_root()
    )


def anchor_vault_root_for_did(
    w3: Web3,
    agent: LocalAccount,
    did: str,
    deployments: dict,
    chain_id: int,
    root: bytes,
) -> AnchorResult:
    """Resolves `did`'s actor from `AgentRegistry`, then anchors `root` under it.

    No bound actor -> `AnchorResult(status=NO_ACTOR)` and no transaction at all.
    """
    registry_address = _singleton(deployments, "AgentRegistry")
    action_anchor_address = _singleton(deployments, "ActionAnchor")
    actor = resolve_actor(w3, registry_address, did)
    if actor is None:
        return AnchorResult(status=NO_ACTOR, actor=None, tx_hash=None, root=root)
    tx_hash = anchor_vault_root(w3, agent, actor, action_anchor_address, chain_id, root)
    return AnchorResult(status="anchored", actor=actor, tx_hash=tx_hash, root=root)


@dataclass
class PrimitivesRegistered:
    did_hash: str
    sovereign_agent: str
    controller: str
    state_anchor: str
    reputation_registry: str
    slasher: str
    verifier_registry: str
    compliance_gate: str
    agent_profile: str
    domain_id: str


_UNKNOWN_DID_SELECTOR = "0x" + keccak(text="UnknownDID()")[:4].hex()


def resolve_did(w3: Web3, registry_address: str, did: str) -> Optional[PrimitivesRegistered]:
    """
    Reads `XibalbaAgentRegistry.resolveDID(did)`. Unlike `isRegisteredAgent`
    (a plain bool getter), `resolveDID` genuinely REVERTS with the custom
    error `UnknownDID()` for a DID that was never registered -- confirmed by
    reading the contract source directly (`XibalbaAgentRegistry.sol`:
    `if (!record.exists) revert UnknownDID();`), not assumed from the ABI
    alone (the ABI's `view` mutability says nothing about whether the
    function can revert). Returns `None` for that case rather than letting
    the revert propagate; returns the full 7-primitive set (plus
    controller/domain) if the DID is already registered. Any OTHER revert
    (unexpected selector, RPC error) is re-raised, not swallowed.

    Exists so `registration.register_agent` can check BEFORE doing any
    work whether this DID already has a real on-chain registration, and
    short-circuit instead of deploying a second, orphaned
    SovereignAgent/StateAnchor pair that `registerPrimitives` would just
    revert `AlreadyRegistered()` on anyway at the very last step -- after
    already spending gas and testnet ITK on the throwaway pair. See
    `registration.py`'s module docstring for the idempotency contract this
    enables.
    """
    registry = _contract(w3, "XibalbaAgentRegistry", address=registry_address)
    try:
        record = registry.functions.resolveDID(did).call()
    except ContractCustomError as exc:
        selector = exc.args[0] if exc.args else None
        if selector == _UNKNOWN_DID_SELECTOR:
            return None
        raise
    # ABI-decoded tuple shape: (primitives_tuple, controller, domainId, registeredAt, exists)
    primitives, controller, domain_id, _registered_at, exists = record
    if not exists:
        return None
    sovereign_agent, state_anchor, reputation_registry, slasher, verifier_registry, compliance_gate, agent_profile = primitives
    return PrimitivesRegistered(
        did_hash=registry.functions.didHash(did).call().hex(),
        sovereign_agent=sovereign_agent,
        controller=controller,
        state_anchor=state_anchor,
        reputation_registry=reputation_registry,
        slasher=slasher,
        verifier_registry=verifier_registry,
        compliance_gate=compliance_gate,
        agent_profile=agent_profile,
        domain_id=domain_id.hex(),
    )


def register_primitives(
    w3: Web3,
    agent: LocalAccount,
    factory_address: str,
    sovereign_agent_address: str,
    state_anchor_address: str,
    did: str,
    domain_id: bytes,
    vertical: int,
    profile_uri: str,
    chain_id: int,
) -> PrimitivesRegistered:
    """
    Calls `AgentPrimitivesFactory.registerPrimitives`, the step that clones
    and initializes the 5 remaining primitives and atomically registers the
    full 7-address set. `vertical` is the `ComplianceGate.Vertical` enum's
    raw uint8 value (0 = None, 1 = Healthcare — see registration.py for the
    string-to-int mapping callers actually use).

    Parses the real `PrimitivesRegistered` event out of the transaction
    receipt rather than trying to predict clone addresses client-side
    (`Clones.clone`'s CREATE-based address depends on the factory's own
    nonce at call time, which this client doesn't track) — the event is the
    authoritative source for what the factory actually deployed.
    """
    factory = _contract(w3, "AgentPrimitivesFactory", address=factory_address)
    receipt, tx_hash = _send_signed(
        w3, agent,
        lambda nonce: factory.functions.registerPrimitives(
            Web3.to_checksum_address(sovereign_agent_address),
            Web3.to_checksum_address(state_anchor_address),
            did,
            domain_id,
            vertical,
            profile_uri,
        ).build_transaction({"from": agent.address, "nonce": nonce, "chainId": chain_id}),
        action="register_primitives",
    )

    # `registerPrimitives` triggers many events across the 5 newly-cloned
    # contracts (their own Initialized/RoleGranted events, etc) in the same
    # receipt. process_receipt tries to decode every log against
    # PrimitivesRegistered's signature and warns loudly for each one that
    # doesn't match — pre-filtering to logs from the factory's own address
    # avoids that noise without changing which event we actually decode.
    # Compared checksummed on both sides (Web3.to_checksum_address), not raw equality --
    # a receipt log address arriving in a different case than factory.address would
    # silently fail this filter and produce exactly the "impossible" error below.
    factory_logs = [
        log for log in receipt["logs"]
        if Web3.to_checksum_address(log["address"]) == Web3.to_checksum_address(factory.address)
    ]
    events = factory.events.PrimitivesRegistered().process_receipt({**receipt, "logs": factory_logs})
    if not events:
        raise RuntimeError(
            "register_primitives transaction succeeded but emitted no "
            "PrimitivesRegistered event — this should be impossible given "
            "AgentPrimitivesFactory.sol always emits it on success. "
            f"tx_hash={tx_hash.hex()} receipt_log_count={len(receipt['logs'])} "
            f"receipt_log_addresses={sorted({log['address'] for log in receipt['logs']})} "
            f"factory_address={factory.address}"
        )
    args = events[0]["args"]
    return PrimitivesRegistered(
        did_hash=args["didHash"].hex(),
        sovereign_agent=args["sovereignAgent"],
        controller=args["controller"],
        state_anchor=args["stateAnchor"],
        reputation_registry=args["reputationRegistry"],
        slasher=args["slasher"],
        verifier_registry=args["verifierRegistry"],
        compliance_gate=args["complianceGate"],
        agent_profile=args["agentProfile"],
        domain_id=args["domainId"].hex(),
    )


def register_core(
    w3: Web3,
    agent: LocalAccount,
    factory_address: str,
    sovereign_agent_address: str,
    state_anchor_address: str,
    did: str,
    domain_id: bytes,
    chain_id: int,
) -> PrimitivesRegistered:
    """Register only the core identity/memory pair.

    Optional assurance, staking, verification, compliance, and profile modules
    are deliberately absent (represented by the zero address) until the caller
    provisions them explicitly.
    """
    factory = _contract(w3, "AgentPrimitivesFactory", address=factory_address)
    _send_signed(
        w3,
        agent,
        lambda nonce: factory.functions.registerCore(
            Web3.to_checksum_address(sovereign_agent_address),
            Web3.to_checksum_address(state_anchor_address),
            did,
            domain_id,
        ).build_transaction({"from": agent.address, "nonce": nonce, "chainId": chain_id}),
        action="register_core",
    )
    return PrimitivesRegistered(
        did_hash=w3.keccak(text=did).hex(),
        sovereign_agent=Web3.to_checksum_address(sovereign_agent_address),
        controller=Web3.to_checksum_address(agent.address),
        state_anchor=Web3.to_checksum_address(state_anchor_address),
        reputation_registry="0x0000000000000000000000000000000000000000",
        slasher="0x0000000000000000000000000000000000000000",
        verifier_registry="0x0000000000000000000000000000000000000000",
        compliance_gate="0x0000000000000000000000000000000000000000",
        agent_profile="0x0000000000000000000000000000000000000000",
        domain_id=domain_id.hex(),
    )


def provision_optional(
    w3: Web3,
    agent: LocalAccount,
    factory_address: str,
    registry_address: str,
    sovereign_agent_address: str,
    capability_mask: int,
    vertical: int,
    profile_uri: str,
    chain_id: int,
) -> PrimitivesRegistered:
    """Provision selected optional modules and read back the canonical record."""
    factory = _contract(w3, "AgentPrimitivesFactory", address=factory_address)
    _send_signed(
        w3,
        agent,
        lambda nonce: factory.functions.provisionOptional(
            Web3.to_checksum_address(sovereign_agent_address),
            capability_mask,
            vertical,
            profile_uri,
        ).build_transaction({"from": agent.address, "nonce": nonce, "chainId": chain_id}),
        action="provision_optional",
    )
    result = _contract(w3, "XibalbaAgentRegistry", address=registry_address).functions.resolveAgent(
        Web3.to_checksum_address(sovereign_agent_address)
    ).call()
    primitives, controller, domain_id, _registered_at, _exists = result
    sovereign, anchor, reputation, slasher, verifier, compliance, profile = primitives
    return PrimitivesRegistered(
        did_hash="",
        sovereign_agent=sovereign,
        controller=controller,
        state_anchor=anchor,
        reputation_registry=reputation,
        slasher=slasher,
        verifier_registry=verifier,
        compliance_gate=compliance,
        agent_profile=profile,
        domain_id=domain_id.hex(),
    )


def domain_exists(w3: Web3, domain_registry_address: str, domain_id: bytes) -> bool:
    """Read-only check for whether `domain_id` has ever been claimed via
    `DomainRegistry.registerDomain` — the third element of the `domains` struct
    getter's tuple (owner, mode, exists, memberCount)."""
    registry = _contract(w3, "DomainRegistry", address=domain_registry_address)
    _owner, _mode, exists, _member_count = _call_with_retry(
        lambda: registry.functions.domains(domain_id).call()
    )
    return exists


def can_join_domain(w3: Web3, domain_registry_address: str, domain_id: bytes, caller: str) -> bool:
    """Read-only mirror of the exact check `AgentPrimitivesFactory.registerPrimitives`
    makes before deploying anything — `False` here (whether because the domain doesn't
    exist, or exists but is Permissioned and `caller` isn't an approved joiner) is what
    reverts as `DomainJoinNotApproved()` deep in a real registration attempt, after gas
    for the SovereignAgent/StateAnchor deploy has already been spent. Always check this
    BEFORE signing anything — see registration.py's `preflight_register_agent`."""
    registry = _contract(w3, "DomainRegistry", address=domain_registry_address)
    return _call_with_retry(
        lambda: registry.functions.canJoin(domain_id, Web3.to_checksum_address(caller)).call()
    )


def register_domain(w3: Web3, signer: LocalAccount, domain_registry_address: str, name: str, chain_id: int, *, open_mode: bool = True) -> str:
    """
    Claims domain `name` in `DomainRegistry`, owned by `signer` — permissionless,
    first-come-first-served, same trust model as ENS second-level names (see
    `DomainRegistry.sol`'s own NatSpec). `open_mode=True` (the default, and the only
    mode `preflight_register_agent`'s `auto_register_domain` ever uses) sets
    `JoinMode.Open`, so `canJoin` returns `True` for any caller afterward, not just
    `signer` -- appropriate for a personal, self-owned per-agent domain. Reverts
    `DomainAlreadyExists()` if the name is already claimed; callers should check
    `domain_exists` first rather than relying on the revert for control flow.
    """
    registry = _contract(w3, "DomainRegistry", address=domain_registry_address)
    mode = 0 if open_mode else 1  # DomainRegistry.JoinMode: Open=0, Permissioned=1
    _, tx_hash = _send_signed(
        w3, signer,
        lambda nonce: registry.functions.registerDomain(name, mode).build_transaction(
            {"from": signer.address, "nonce": nonce, "chainId": chain_id}
        ),
        action="register_domain",
    )
    return tx_hash.hex()


def factory_has_registrar_role(w3: Web3, registry_address: str, factory_address: str) -> bool:
    """Read-only check for whether `factory_address` holds `REGISTRAR_ROLE` on
    `XibalbaAgentRegistry` -- a fixed precondition `AgentPrimitivesFactory.
    registerPrimitives` depends on for `registry.registerPrimitives`/
    `domainRegistry.recordJoin` to succeed. See registration.py's
    `preflight_register_agent`."""
    from eth_utils import keccak

    registrar_role = keccak(text="REGISTRAR_ROLE")
    registry = _contract(w3, "XibalbaAgentRegistry", address=registry_address)
    return _call_with_retry(
        lambda: registry.functions.hasRole(registrar_role, Web3.to_checksum_address(factory_address)).call()
    )


# --- XibalbaNameService (XNS) --------------------------------------------------------------
# Moved here from integrity-cli's own chain.py (registration v3 CLI redesign, decision D4: one
# chain layer). Every write is routed through the caller's own `SovereignAgent.execute`:
# XNS gates on `isRegisteredAgent(msg.sender)`, and only the SovereignAgent CONTRACT is a
# registered agent. Signed by the controller EOA, a direct call would always revert.


def _xns_calldata(w3: Web3, xns_address: str, fn: str, handle: str) -> bytes:
    xns = _contract(w3, "XibalbaNameService", address=xns_address)
    return bytes.fromhex(xns.encode_abi(fn, args=[handle])[2:])


def xns_register(
    w3: Web3, agent: LocalAccount, sovereign_agent_address: str, xns_address: str, handle: str, chain_id: int
) -> dict:
    """`XibalbaNameService.register(handle)` via the agent's `SovereignAgent.execute`.

    Not pre-checked client-side: the contract is the authority, and reverts
    (`NotRegisteredAgent`, `HandleAlreadyRegistered`) surface as web3 errors.
    """
    calldata = _xns_calldata(w3, xns_address, "register", handle)
    return execute_via_agent(w3, agent, sovereign_agent_address, xns_address, calldata, chain_id)


def xns_set_primary_handle(
    w3: Web3, agent: LocalAccount, sovereign_agent_address: str, xns_address: str, handle: str, chain_id: int
) -> dict:
    calldata = _xns_calldata(w3, xns_address, "setPrimaryHandle", handle)
    return execute_via_agent(w3, agent, sovereign_agent_address, xns_address, calldata, chain_id)


def xns_release(
    w3: Web3, agent: LocalAccount, sovereign_agent_address: str, xns_address: str, handle: str, chain_id: int
) -> dict:
    calldata = _xns_calldata(w3, xns_address, "release", handle)
    return execute_via_agent(w3, agent, sovereign_agent_address, xns_address, calldata, chain_id)


def xns_resolve(w3: Web3, xns_address: str, handle: str) -> Optional[str]:
    """Read-only: the SovereignAgent owning `handle`, or None (`HandleNotFound` reverts)."""
    xns = _contract(w3, "XibalbaNameService", address=xns_address)
    try:
        return xns.functions.resolve(handle).call()
    except Exception:  # noqa: BLE001 -- any revert (HandleNotFound) means "not found"
        return None


def xns_primary_handle(w3: Web3, xns_address: str, sovereign_agent: str) -> str:
    """Read-only: the agent's primary handle, or "" if it has none."""
    xns = _contract(w3, "XibalbaNameService", address=xns_address)
    return xns.functions.primaryHandle(Web3.to_checksum_address(sovereign_agent)).call()
