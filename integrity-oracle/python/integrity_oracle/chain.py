"""Read-only EVM on-chain client via `web3.py` (port of `chain.rs`)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eth_utils import to_checksum_address
from web3 import AsyncHTTPProvider, AsyncWeb3
from web3.exceptions import ContractLogicError

from integrity_oracle.merkle import keccak256

logger = logging.getLogger(__name__)

ZERO_ADDRESS: str = "0x0000000000000000000000000000000000000000"
UNKNOWN_DID_SELECTOR: str = "0x4c2a24b3"


class ChainError(RuntimeError):
    """Base error for on-chain read operations."""


class DeploymentsFileError(ChainError):
    pass


class UnknownDidError(ChainError):
    def __init__(self, did: str) -> None:
        self.did = did
        super().__init__(f"no agent registered for DID {did}")


class UnknownAgentError(ChainError):
    def __init__(self, address: str) -> None:
        self.address = address
        super().__init__(f"no agent registered for SovereignAgent address {address}")


class MissingSingletonError(ChainError):
    def __init__(self, name: str) -> None:
        self.singleton_name = name
        super().__init__(
            f"required singleton '{name}' is missing from the deployments file "
            "(not deployed on this network)"
        )


@dataclass(frozen=True)
class PrimitiveSet:
    sovereign_agent: str
    state_anchor: str
    reputation_registry: str
    slasher: str
    verifier_registry: str
    compliance_gate: str
    agent_profile: str


@dataclass(frozen=True)
class AgentRecord:
    primitives: PrimitiveSet
    controller: str
    domain_id: bytes
    registered_at: int


@dataclass(frozen=True)
class V3AgentRecord:
    pubkey: bytes
    guardian: str
    actor: str
    domain_id: bytes
    uri: str
    registered_at: int
    retired_at: int
    proof_kind: int


@dataclass(frozen=True)
class BaaInfo:
    address: str
    covered_entity: str
    business_associate: str
    agreement_hash: bytes
    required_collateral: int
    status: int


@dataclass(frozen=True)
class Erc8004OnChainIdentity:
    owner: str
    uri: str
    wallet: str | None


# Minimal ABIs matching `chain.rs`'s `sol!` blocks field-for-field.
_PRIMITIVE_SET_COMPONENTS = [
    {"name": "sovereignAgent", "type": "address"},
    {"name": "stateAnchor", "type": "address"},
    {"name": "reputationRegistry", "type": "address"},
    {"name": "slasher", "type": "address"},
    {"name": "verifierRegistry", "type": "address"},
    {"name": "complianceGate", "type": "address"},
    {"name": "agentProfile", "type": "address"},
]

_AGENT_RECORD_OUTPUT = [
    {
        "name": "record",
        "type": "tuple",
        "components": [
            {"name": "primitives", "type": "tuple", "components": _PRIMITIVE_SET_COMPONENTS},
            {"name": "controller", "type": "address"},
            {"name": "domainId", "type": "bytes32"},
            {"name": "registeredAt", "type": "uint256"},
            {"name": "exists", "type": "bool"},
        ],
    }
]

_XIBALBA_AGENT_REGISTRY_ABI = [
    {
        "name": "resolveDID",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "did", "type": "string"}],
        "outputs": _AGENT_RECORD_OUTPUT,
    },
    {
        "name": "resolveAgent",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "sovereignAgent", "type": "address"}],
        "outputs": _AGENT_RECORD_OUTPUT,
    },
    {
        "name": "isRegisteredAgent",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "sovereignAgent", "type": "address"}],
        "outputs": [{"name": "", "type": "bool"}],
    },
]

_AGENT_REGISTRY_V3_ABI = [
    {
        "name": "resolve",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "fingerprint", "type": "bytes32"}],
        "outputs": [
            {
                "name": "",
                "type": "tuple",
                "components": [
                    {"name": "pubkey", "type": "bytes32"},
                    {"name": "guardian", "type": "address"},
                    {"name": "actor", "type": "address"},
                    {"name": "domainId", "type": "bytes32"},
                    {"name": "uri", "type": "string"},
                    {"name": "registeredAt", "type": "uint64"},
                    {"name": "retiredAt", "type": "uint64"},
                    {"name": "proofKind", "type": "uint8"},
                ],
            }
        ],
    }
]

_REPUTATION_REGISTRY_ABI = [
    {
        "name": "effectiveScore",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "agent", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "name": "isZkBoosted",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "agent", "type": "address"}],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "name": "zkIdentityCommitment",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "bytes32"}],
    },
    {
        "name": "assuranceTierConfigured",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "name": "assuranceTier",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint8"}],
    },
    {
        "name": "assuranceTierCeiling",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]

_ERC8004_ABI = [
    {
        "name": "ownerOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "agentId", "type": "uint256"}],
        "outputs": [{"name": "", "type": "address"}],
    },
    {
        "name": "tokenURI",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "agentId", "type": "uint256"}],
        "outputs": [{"name": "", "type": "string"}],
    },
    {
        "name": "getAgentWallet",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "agentId", "type": "uint256"}],
        "outputs": [{"name": "", "type": "address"}],
    },
]

_STATE_ANCHOR_ABI = [
    {
        "name": "latestRoot",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "bytes32"}],
    },
    {
        "name": "latestEpoch",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "name": "latestTimestamp",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
]

_COMPLIANCE_GATE_ABI = [
    {
        "name": "vertical",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint8"}],
    },
    {
        "name": "isHealthcareCompliant",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "coveredEntity", "type": "address"}],
        "outputs": [{"name": "", "type": "bool"}],
    },
]

_XNS_ABI = [
    {
        "name": "resolve",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "handle", "type": "string"}],
        "outputs": [{"name": "sovereignAgent", "type": "address"}],
    },
    {
        "name": "handleExists",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "handle", "type": "string"}],
        "outputs": [{"name": "", "type": "bool"}],
    },
    {
        "name": "primaryHandle",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "sovereignAgent", "type": "address"}],
        "outputs": [{"name": "", "type": "string"}],
    },
]

_SMART_BAA_FACTORY_ABI = [
    {
        "name": "baaOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "coveredEntity", "type": "address"},
            {"name": "businessAssociate", "type": "address"},
        ],
        "outputs": [{"name": "", "type": "address"}],
    },
    {
        "name": "BAACreated",
        "type": "event",
        "anonymous": False,
        "inputs": [
            {"indexed": True, "name": "coveredEntity", "type": "address"},
            {"indexed": True, "name": "businessAssociate", "type": "address"},
            {"indexed": False, "name": "baa", "type": "address"},
            {"indexed": False, "name": "agreementHash", "type": "bytes32"},
        ],
    },
]

_SMART_BAA_ABI = [
    {
        "name": "coveredEntity",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "address"}],
    },
    {
        "name": "businessAssociate",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "address"}],
    },
    {
        "name": "agreementHash",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "bytes32"}],
    },
    {
        "name": "requiredCollateral",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint256"}],
    },
    {
        "name": "status",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "uint8"}],
    },
]

_ERC20_BALANCE_ABI = [
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "account", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    }
]


def is_unknown_did_revert(message: str, data: str | None) -> bool:
    """True iff an RPC revert payload carries the `UnknownDID()` selector `0x4c2a24b3`."""
    if not data or "revert" not in message.lower():
        return False
    normalized = data.lower()
    if not normalized.startswith("0x"):
        normalized = f"0x{normalized}"
    return normalized.startswith(UNKNOWN_DID_SELECTOR)


def _decode_agent_record(raw: tuple[Any, ...]) -> tuple[AgentRecord, bool]:
    prims, controller, domain_id, registered_at, exists = raw
    return (
        AgentRecord(
            primitives=PrimitiveSet(
                sovereign_agent=to_checksum_address(prims[0]),
                state_anchor=to_checksum_address(prims[1]),
                reputation_registry=to_checksum_address(prims[2]),
                slasher=to_checksum_address(prims[3]),
                verifier_registry=to_checksum_address(prims[4]),
                compliance_gate=to_checksum_address(prims[5]),
                agent_profile=to_checksum_address(prims[6]),
            ),
            controller=to_checksum_address(controller),
            domain_id=bytes(domain_id),
            registered_at=int(registered_at),
        ),
        bool(exists),
    )


class ChainClient:
    """Read-only EVM client backed by `web3.AsyncWeb3`."""

    def __init__(
        self,
        w3: AsyncWeb3,
        chain_id: int,
        registry_address: str,
        *,
        integrity_token_address: str | None = None,
        smart_baa_factory_address: str | None = None,
        xibalba_name_service_address: str | None = None,
        agent_registry_address: str | None = None,
    ) -> None:
        self._w3 = w3
        self._chain_id = chain_id
        self._registry_address = to_checksum_address(registry_address)
        self._integrity_token_address = (
            to_checksum_address(integrity_token_address) if integrity_token_address else None
        )
        self._smart_baa_factory_address = (
            to_checksum_address(smart_baa_factory_address) if smart_baa_factory_address else None
        )
        self._xibalba_name_service_address = (
            to_checksum_address(xibalba_name_service_address)
            if xibalba_name_service_address
            else None
        )
        self._agent_registry_address = (
            to_checksum_address(agent_registry_address) if agent_registry_address else None
        )

    @classmethod
    async def connect(cls, rpc_url: str, deployments_file: Path) -> ChainClient:
        try:
            parsed = json.loads(deployments_file.read_text(encoding="utf-8"))
            singletons = parsed["singletons"]
            registry_addr = singletons["XibalbaAgentRegistry"]
        except Exception as exc:
            raise DeploymentsFileError(
                f"failed to read/parse deployments file {deployments_file}: {exc}"
            ) from exc

        w3 = AsyncWeb3(AsyncHTTPProvider(rpc_url))
        try:
            chain_id = int(await w3.eth.chain_id)
        except Exception as exc:
            raise ChainError(f"RPC transport error: {exc}") from exc

        return cls(
            w3=w3,
            chain_id=chain_id,
            registry_address=registry_addr,
            integrity_token_address=singletons.get("IntegrityToken"),
            smart_baa_factory_address=singletons.get("SmartBAAFactory"),
            xibalba_name_service_address=singletons.get("XibalbaNameService"),
            agent_registry_address=singletons.get("AgentRegistry"),
        )

    @property
    def chain_id(self) -> int:
        return self._chain_id

    @property
    def agent_registry_address(self) -> str | None:
        return self._agent_registry_address

    @property
    def smart_baa_factory(self) -> str | None:
        return self._smart_baa_factory_address

    @property
    def xibalba_name_service(self) -> str | None:
        return self._xibalba_name_service_address

    @staticmethod
    def did_hash(did: str) -> bytes:
        return keccak256(did.encode("utf-8"))

    async def latest_block_number(self) -> int:
        try:
            return int(await self._w3.eth.block_number)
        except Exception as exc:
            raise ChainError(f"RPC transport error: {exc}") from exc

    async def finalized_block(self) -> tuple[int, bytes] | None:
        try:
            block = await self._w3.eth.get_block("finalized")
        except Exception as exc:
            raise ChainError(f"RPC transport error: {exc}") from exc
        if block is None:
            return None
        return int(block["number"]), bytes(block["hash"])

    async def resolve_agent_record(self, fingerprint: bytes) -> tuple[int, V3AgentRecord]:
        if self._agent_registry_address is None:
            raise MissingSingletonError("AgentRegistry")
        block = await self.latest_block_number()
        contract = self._w3.eth.contract(
            address=self._agent_registry_address, abi=_AGENT_REGISTRY_V3_ABI
        )
        try:
            raw = await contract.functions.resolve(fingerprint).call(block_identifier=block)
        except Exception as exc:
            raise ChainError(f"on-chain call failed: {exc}") from exc
        return block, V3AgentRecord(
            pubkey=bytes(raw[0]),
            guardian=to_checksum_address(raw[1]),
            actor=to_checksum_address(raw[2]),
            domain_id=bytes(raw[3]),
            uri=str(raw[4]),
            registered_at=int(raw[5]),
            retired_at=int(raw[6]),
            proof_kind=int(raw[7]),
        )

    async def resolve_primitives_by_did(self, did: str) -> AgentRecord:
        contract = self._w3.eth.contract(
            address=self._registry_address, abi=_XIBALBA_AGENT_REGISTRY_ABI
        )
        try:
            raw = await contract.functions.resolveDID(did).call()
        except ContractLogicError as exc:
            data = getattr(exc, "data", None)
            if is_unknown_did_revert(str(exc), data if isinstance(data, str) else None):
                logger.warning("resolveDID: DID %s not registered on this chain", did)
            else:
                logger.error("resolveDID contract call failed for DID %s: %s", did, exc)
            raise UnknownDidError(did) from exc
        except Exception as exc:
            logger.error("resolveDID contract call failed for DID %s: %s", did, exc)
            raise UnknownDidError(did) from exc

        record, exists = _decode_agent_record(raw)
        if not exists:
            raise UnknownDidError(did)
        return record

    async def resolve_primitives_by_address(self, sovereign_agent: str) -> AgentRecord:
        addr = to_checksum_address(sovereign_agent)
        contract = self._w3.eth.contract(
            address=self._registry_address, abi=_XIBALBA_AGENT_REGISTRY_ABI
        )
        try:
            raw = await contract.functions.resolveAgent(addr).call()
        except Exception as exc:
            raise UnknownAgentError(addr) from exc
        record, exists = _decode_agent_record(raw)
        if not exists:
            raise UnknownAgentError(addr)
        return record

    async def effective_score(self, reputation_registry: str, agent: str) -> int:
        c = self._w3.eth.contract(
            address=to_checksum_address(reputation_registry), abi=_REPUTATION_REGISTRY_ABI
        )
        return int(await c.functions.effectiveScore(to_checksum_address(agent)).call())

    async def is_zk_boosted(self, reputation_registry: str, agent: str) -> bool:
        c = self._w3.eth.contract(
            address=to_checksum_address(reputation_registry), abi=_REPUTATION_REGISTRY_ABI
        )
        return bool(await c.functions.isZkBoosted(to_checksum_address(agent)).call())

    async def zk_identity_commitment(self, reputation_registry: str) -> bytes:
        c = self._w3.eth.contract(
            address=to_checksum_address(reputation_registry), abi=_REPUTATION_REGISTRY_ABI
        )
        return bytes(await c.functions.zkIdentityCommitment().call())

    async def assurance_tier_state(self, reputation_registry: str) -> tuple[bool, int, int]:
        c = self._w3.eth.contract(
            address=to_checksum_address(reputation_registry), abi=_REPUTATION_REGISTRY_ABI
        )
        configured = bool(await c.functions.assuranceTierConfigured().call())
        tier = int(await c.functions.assuranceTier().call())
        ceiling = int(await c.functions.assuranceTierCeiling().call())
        return configured, tier, ceiling

    async def compliance_vertical(self, compliance_gate: str) -> int:
        c = self._w3.eth.contract(
            address=to_checksum_address(compliance_gate), abi=_COMPLIANCE_GATE_ABI
        )
        return int(await c.functions.vertical().call())

    async def is_healthcare_compliant(
        self, compliance_gate: str, covered_entity: str
    ) -> bool:
        c = self._w3.eth.contract(
            address=to_checksum_address(compliance_gate), abi=_COMPLIANCE_GATE_ABI
        )
        return bool(
            await c.functions.isHealthcareCompliant(to_checksum_address(covered_entity)).call()
        )

    async def handle_exists(self, xns: str, handle: str) -> bool:
        c = self._w3.eth.contract(address=to_checksum_address(xns), abi=_XNS_ABI)
        return bool(await c.functions.handleExists(handle).call())

    async def resolve_handle(self, xns: str, handle: str) -> str:
        c = self._w3.eth.contract(address=to_checksum_address(xns), abi=_XNS_ABI)
        if not await c.functions.handleExists(handle).call():
            return ZERO_ADDRESS
        return to_checksum_address(await c.functions.resolve(handle).call())

    async def primary_handle(self, xns: str, agent: str) -> str:
        c = self._w3.eth.contract(address=to_checksum_address(xns), abi=_XNS_ABI)
        return str(await c.functions.primaryHandle(to_checksum_address(agent)).call())

    async def read_erc8004_identity(
        self, registry: str, agent_id: int
    ) -> Erc8004OnChainIdentity:
        c = self._w3.eth.contract(address=to_checksum_address(registry), abi=_ERC8004_ABI)
        owner = to_checksum_address(await c.functions.ownerOf(agent_id).call())
        uri = str(await c.functions.tokenURI(agent_id).call())
        wallet: str | None = None
        try:
            w_raw = to_checksum_address(await c.functions.getAgentWallet(agent_id).call())
            if w_raw.lower() != ZERO_ADDRESS:
                wallet = w_raw
        except Exception:  # noqa: BLE001
            wallet = None
        return Erc8004OnChainIdentity(owner=owner, uri=uri, wallet=wallet)

    async def memory_state(self, state_anchor: str) -> tuple[bytes, int]:
        c = self._w3.eth.contract(address=to_checksum_address(state_anchor), abi=_STATE_ANCHOR_ABI)
        root = bytes(await c.functions.latestRoot().call())
        epoch = int(await c.functions.latestEpoch().call())
        return root, epoch

    async def latest_anchor_activity(self, state_anchor: str) -> tuple[int, int]:
        c = self._w3.eth.contract(address=to_checksum_address(state_anchor), abi=_STATE_ANCHOR_ABI)
        epoch = int(await c.functions.latestEpoch().call())
        ts = int(await c.functions.latestTimestamp().call())
        return epoch, ts

    async def read_baas_for_agent(self, factory: str, business_associate: str) -> list[BaaInfo]:
        ba_addr = to_checksum_address(business_associate)
        factory_c = self._w3.eth.contract(
            address=to_checksum_address(factory), abi=_SMART_BAA_FACTORY_ABI
        )
        events = await factory_c.events.BAACreated().get_logs(from_block=0)
        out: list[BaaInfo] = []
        for ev in events:
            args = ev["args"]
            if to_checksum_address(args["businessAssociate"]) != ba_addr:
                continue
            baa_addr = to_checksum_address(args["baa"])
            baa_c = self._w3.eth.contract(address=baa_addr, abi=_SMART_BAA_ABI)
            status = int(await baa_c.functions.status().call())
            collateral = int(await baa_c.functions.requiredCollateral().call())
            out.append(
                BaaInfo(
                    address=baa_addr,
                    covered_entity=to_checksum_address(args["coveredEntity"]),
                    business_associate=ba_addr,
                    agreement_hash=bytes(args["agreementHash"]),
                    required_collateral=collateral,
                    status=status,
                )
            )
        return out

    async def itk_balance_of(self, account: str) -> int:
        if self._integrity_token_address is None:
            raise MissingSingletonError("IntegrityToken")
        c = self._w3.eth.contract(
            address=self._integrity_token_address, abi=_ERC20_BALANCE_ABI
        )
        return int(await c.functions.balanceOf(to_checksum_address(account)).call())
