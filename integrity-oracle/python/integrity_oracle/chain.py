"""Read-only on-chain client for self-sovereign per-agent primitives.

Matches chain.rs.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from web3 import AsyncWeb3, Web3
from web3.providers import AsyncHTTPProvider

logger = logging.getLogger(__name__)

UNKNOWN_DID_SELECTOR = bytes.fromhex("4c2a24b3")  # cast sig "UnknownDID()"


class ChainError(Exception):
    """Base error for blockchain RPC and contract calls."""


class DeploymentsFileError(ChainError):
    pass


class TransportError(ChainError):
    pass


class ContractError(ChainError):
    pass


class UnknownDidError(ChainError):
    pass


class MissingSingletonError(ChainError):
    pass


@dataclass
class PrimitiveSet:
    sovereign_agent: str
    state_anchor: str
    reputation_registry: str
    slasher: str
    verifier_registry: str
    compliance_gate: str
    agent_profile: str


@dataclass
class AgentRecord:
    primitives: PrimitiveSet
    controller: str
    domain_id: bytes
    registered_at: int


@dataclass
class BaaInfo:
    address: str
    covered_entity: str
    business_associate: str
    agreement_hash: bytes
    required_collateral: int
    status: int


@dataclass
class Erc8004OnChainIdentity:
    account: str
    agent_id: int
    reputation_contract: str


# Minimal ABIs for read-only contract calls
XIBALBA_AGENT_REGISTRY_ABI = [
    {
        "inputs": [{"name": "did", "type": "string"}],
        "name": "resolveDID",
        "outputs": [
            {
                "components": [
                    {"name": "sovereignAgent", "type": "address"},
                    {"name": "stateAnchor", "type": "address"},
                    {"name": "reputationRegistry", "type": "address"},
                    {"name": "slasher", "type": "address"},
                    {"name": "verifierRegistry", "type": "address"},
                    {"name": "complianceGate", "type": "address"},
                    {"name": "agentProfile", "type": "address"},
                ],
                "name": "primitives",
                "type": "tuple",
            },
            {"name": "controller", "type": "address"},
            {"name": "domainId", "type": "bytes32"},
            {"name": "registeredAt", "type": "uint256"},
        ],
        "stateMutability": "view",
        "type": "function",
    }
]

AGENT_REGISTRY_ABI = [
    {
        "inputs": [{"name": "fingerprint", "type": "bytes32"}],
        "name": "resolve",
        "outputs": [
            {
                "components": [
                    {"name": "guardian", "type": "address"},
                    {"name": "actor", "type": "address"},
                    {"name": "domainId", "type": "bytes32"},
                    {"name": "uri", "type": "string"},
                    {"name": "registeredAt", "type": "uint64"},
                    {"name": "retiredAt", "type": "uint64"},
                    {"name": "proofKind", "type": "uint8"},
                ],
                "name": "",
                "type": "tuple",
            }
        ],
        "stateMutability": "view",
        "type": "function",
    }
]


class ChainClient:
    """Async Web3 client to read on-chain registry state."""

    def __init__(
        self,
        w3: AsyncWeb3,
        chain_id: int,
        registry_address: str,
        integrity_token_address: str | None = None,
        smart_baa_factory_address: str | None = None,
        xibalba_name_service_address: str | None = None,
        agent_registry_address: str | None = None,
    ):
        self.w3 = w3
        self._chain_id = chain_id
        self.registry_address = Web3.to_checksum_address(registry_address)
        self.integrity_token_address = (
            Web3.to_checksum_address(integrity_token_address) if integrity_token_address else None
        )
        self.smart_baa_factory_address = (
            Web3.to_checksum_address(smart_baa_factory_address) if smart_baa_factory_address else None
        )
        self.xibalba_name_service_address = (
            Web3.to_checksum_address(xibalba_name_service_address) if xibalba_name_service_address else None
        )
        self.agent_registry_address = (
            Web3.to_checksum_address(agent_registry_address) if agent_registry_address else None
        )

    @classmethod
    async def connect(cls, rpc_url: str, deployments_file: Path | str) -> ChainClient:
        """Connects to rpc_url and reads deployments JSON file."""
        p = Path(deployments_file)
        if not p.exists():
            raise DeploymentsFileError(f"deployments file not found: {p}")

        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            raise DeploymentsFileError(f"failed to read deployments file: {e}") from e

        singletons = data.get("singletons", {})
        registry_addr = singletons.get("xibalbaAgentRegistry")
        if not registry_addr:
            raise DeploymentsFileError("missing singletons.xibalbaAgentRegistry in deployments file")

        from integrity_oracle.transport_security import validate_endpoint_url

        validate_endpoint_url(rpc_url, name="RPC_URL", allow_sensitive_query=True)
        provider = AsyncHTTPProvider(rpc_url)
        w3 = AsyncWeb3(provider)
        try:
            chain_id = await w3.eth.chain_id
        except Exception as e:
            raise TransportError(f"failed to query chain id: {e}") from e

        return cls(
            w3=w3,
            chain_id=chain_id,
            registry_address=registry_addr,
            integrity_token_address=singletons.get("integrityToken"),
            smart_baa_factory_address=singletons.get("smartBaaFactory"),
            xibalba_name_service_address=singletons.get("xibalbaNameService"),
            agent_registry_address=singletons.get("agentRegistry"),
        )

    @property
    def chain_id(self) -> int:
        return self._chain_id

    async def latest_block_number(self) -> int:
        try:
            return await self.w3.eth.block_number
        except Exception as e:
            raise TransportError(f"failed to fetch block number: {e}") from e

    async def resolve_primitives_by_did(self, did: str) -> AgentRecord:
        """Resolves full 7-address PrimitiveSet by DID from XibalbaAgentRegistry."""
        contract = self.w3.eth.contract(address=self.registry_address, abi=XIBALBA_AGENT_REGISTRY_ABI)
        try:
            result = await contract.functions.resolveDID(did).call()
            prims, controller, domain_id, registered_at = result
            return AgentRecord(
                primitives=PrimitiveSet(
                    sovereign_agent=prims[0].lower(),
                    state_anchor=prims[1].lower(),
                    reputation_registry=prims[2].lower(),
                    slasher=prims[3].lower(),
                    verifier_registry=prims[4].lower(),
                    compliance_gate=prims[5].lower(),
                    agent_profile=prims[6].lower(),
                ),
                controller=controller.lower(),
                domain_id=bytes(domain_id),
                registered_at=registered_at,
            )
        except Exception as e:
            err_str = str(e)
            if "0x4c2a24b3" in err_str or "UnknownDID" in err_str:
                logger.warning("resolveDID: DID %s not registered on this chain", did)
                raise UnknownDidError(f"unknown DID: {did}") from e
            logger.error("resolveDID contract call failed for DID %s: %s", did, e)
            raise ContractError(f"resolveDID failed: {e}") from e

    async def resolve_agent_record(self, fingerprint: bytes) -> tuple[int, dict[str, Any]]:
        """Resolves AgentRecord by fingerprint from AgentRegistry."""
        if not self.agent_registry_address:
            raise MissingSingletonError("AgentRegistry address not configured")

        contract = self.w3.eth.contract(address=self.agent_registry_address, abi=AGENT_REGISTRY_ABI)
        block = await self.latest_block_number()
        try:
            rec = await contract.functions.resolve(fingerprint).call(block_identifier=block)
            record_dict = {
                "guardian": rec[0].lower(),
                "actor": rec[1].lower() if rec[1] != "0x0000000000000000000000000000000000000000" else None,
                "domain_id": bytes(rec[2]).hex(),
                "uri": rec[3],
                "registered_at": rec[4],
                "retired_at": rec[5] if rec[5] > 0 else None,
                "proof_kind": rec[6],
            }
            return block, record_dict
        except Exception as e:
            raise ContractError(f"resolve agent record failed: {e}") from e
