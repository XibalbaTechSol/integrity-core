"""Ontology projections for harness hooks (opt-in: `integrity-sdk[ontology]`).

Pre-tool, a hook payload becomes an `xb:ActionProposal` graph that the closed
SHACL shape can judge before the tool runs. Post-tool, the same invocation
becomes a small PROV-O lineage graph (activity -> proposal -> result entity)
for evidence export.

Two honesty constraints shape this module:

* Hashes only. Hook payloads keep the SDK's bounded-telemetry rule: raw tool
  arguments/results never enter the graph, only their JCS hashes (the same
  `tool_input_hash` the telemetry envelope carries).
* No fabricated spans. A hook payload carries no signature, so the lineage
  graph is plain `prov:Activity`, NOT `xb:Span` -- claiming the span shape
  would require inventing the signature it exists to verify. The signed span
  is minted where the signature actually exists (the BCC commitment path);
  this module links the hook-side activity to that proposal instead.

`xibalba_ontology` and `rdflib` are imported lazily so the dependency-light
core (see tests/unit/test_import_hygiene.py) never drags them in.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # annotation only
    from rdflib import Graph


class AgentRegistrationInvalid(ValueError):
    """A registration payload does not match the ``agent-registration`` shape.

    Carries the flattened SHACL reasons so an HTTP caller can reject with them
    instead of a generic 400.
    """

    def __init__(self, result: Any):
        self.result = result
        self.reasons: list[dict[str, str]] = result.reasons()
        detail = "; ".join(result.messages()) or "shape not satisfied"
        super().__init__(f"agent-registration: {detail}")

    def to_dict(self) -> dict[str, Any]:
        return {"conforms": False, "reasons": self.reasons}


class Erc8004BindingInvalid(ValueError):
    """An ERC-8004 passport binding does not match the v0.7 ``erc8004-binding`` shape."""

    def __init__(self, result: Any):
        self.result = result
        self.reasons: list[dict[str, str]] = result.reasons()
        detail = "; ".join(result.messages()) or "shape not satisfied"
        super().__init__(f"erc8004-binding: {detail}")

    def to_dict(self) -> dict[str, Any]:
        return {"conforms": False, "reasons": self.reasons}


#: Mapping of Oracle/API binding state aliases onto v0.7 ``xb:BindingState`` individuals.
_BINDING_STATE_MAP: dict[str, str] = {
    "verified": "BindingVerified",
    "bindingverified": "BindingVerified",
    "pending": "BindingPending",
    "stale": "BindingPending",
    "bindingpending": "BindingPending",
    "revoked": "BindingRevoked",
    "transfer_conflict": "BindingRevoked",
    "transferconflict": "BindingRevoked",
    "bindingrevoked": "BindingRevoked",
}


def erc8004_binding_graph(binding: Any, *, subject_did: str) -> "Graph":
    """Project an ERC-8004 passport record onto the v0.7 ``erc8004-binding`` vocabulary.

    An ERC-8004 passport is an ``xb:Erc8004Identity`` credential bound to one
    durable ``xb:Subject`` — never the subject itself and never a fleet key.
    """
    from collections.abc import Mapping
    import hashlib
    from rdflib import Graph, Literal, URIRef
    from rdflib.namespace import RDF, XSD

    if not isinstance(binding, Mapping):
        raise TypeError(f"ERC-8004 binding must be a mapping, got {type(binding).__name__}")

    _, _, _, XB = _require_registration_ontology()
    from xibalba_ontology.namespaces import XBI, bind_all

    graph = Graph()
    bind_all(graph)

    subj_key = hashlib.sha256(str(subject_did).strip().encode("utf-8")).hexdigest()[:16]
    subject_node = XBI[f"subject/{subj_key}"]
    graph.add((subject_node, RDF.type, XB.Subject))

    registry = str(
        binding.get("registry")
        or binding.get("identity_registry_address")
        or binding.get("registry_address")
        or ""
    ).strip()
    chain_id = binding.get("chain_id")
    token_id = binding.get("token_id")
    if token_id is None:
        token_id = binding.get("agent_token_id")

    ident_seed = f"{registry.lower()}:{chain_id}:{token_id}:{subject_did}"
    ident_key = hashlib.sha256(ident_seed.encode("utf-8")).hexdigest()[:16]
    ident_node = XBI[f"erc8004/{ident_key}"]
    graph.add((ident_node, RDF.type, XB.Erc8004Identity))
    graph.add((ident_node, XB.hasSubject, subject_node))

    if registry:
        graph.add((ident_node, XB.erc8004Registry, Literal(registry, datatype=XSD.string)))
    if chain_id is not None and str(chain_id).strip() != "":
        try:
            graph.add((ident_node, XB.chainId, Literal(int(chain_id), datatype=XSD.nonNegativeInteger)))
        except (TypeError, ValueError):
            graph.add((ident_node, XB.chainId, Literal(str(chain_id), datatype=XSD.string)))
    if token_id is not None and str(token_id).strip() != "":
        try:
            graph.add((ident_node, XB.erc8004TokenId, Literal(int(token_id), datatype=XSD.nonNegativeInteger)))
        except (TypeError, ValueError):
            graph.add((ident_node, XB.erc8004TokenId, Literal(str(token_id), datatype=XSD.string)))

    raw_state = str(binding.get("binding_state") or binding.get("binding_status") or "").strip().lower()
    state_name = _BINDING_STATE_MAP.get(raw_state)
    if state_name:
        state_node = XB[state_name]
        graph.add((state_node, RDF.type, XB.BindingState))
        graph.add((ident_node, XB.bindingState, state_node))

    reg_uri = binding.get("registration_uri") or binding.get("agent_uri")
    if reg_uri:
        graph.add((ident_node, XB.registrationUri, Literal(str(reg_uri).strip(), datatype=XSD.string)))

    reg_sha = binding.get("registration_sha256")
    if reg_sha:
        graph.add((ident_node, XB.registrationSha256, Literal(str(reg_sha).strip(), datatype=XSD.string)))

    nft_owner = binding.get("nft_owner") or binding.get("nft_owner_address") or binding.get("owner")
    if nft_owner:
        graph.add((ident_node, XB.nftOwner, Literal(str(nft_owner).strip(), datatype=XSD.string)))

    agent_wallet = binding.get("agent_wallet") or binding.get("agent_wallet_address")
    if agent_wallet:
        graph.add((ident_node, XB.agentWallet, Literal(str(agent_wallet).strip(), datatype=XSD.string)))

    verified_at = binding.get("verified_at")
    if verified_at:
        stamp = verified_at.isoformat() if isinstance(verified_at, datetime) else str(verified_at).strip()
        graph.add((ident_node, XB.verifiedAt, Literal(stamp, datatype=XSD.dateTime)))

    return graph


def validate_erc8004_binding(
    binding: Any, *, subject_did: str, raise_on_fail: bool = False
) -> Any:
    """Validate one ERC-8004 passport binding against the v0.7 ``erc8004-binding`` shape."""
    xo, _, _, _ = _require_registration_ontology()
    graph = erc8004_binding_graph(binding, subject_did=subject_did)
    result = xo.validate(graph, "erc8004-binding", inference="none")
    if raise_on_fail and not result.conforms:
        raise Erc8004BindingInvalid(result)
    return result


def _require_ontology():
    try:
        import xibalba_ontology
        from xibalba_ontology.adapters import proposal_to_graph, proposal_uri
    except ImportError as exc:
        raise ImportError(
            "ontology projections require xibalba-ontology: "
            "pip install 'integrity-sdk[ontology]'"
        ) from exc
    return xibalba_ontology, proposal_to_graph, proposal_uri


def _require_registration_ontology():
    try:
        import xibalba_ontology
        from xibalba_ontology.adapters import agent_to_graph, tenant_uri
        from xibalba_ontology.namespaces import XB
    except ImportError as exc:
        raise ImportError(
            "agent registration validation requires xibalba-ontology: "
            "pip install 'integrity-sdk[ontology]'"
        ) from exc
    return xibalba_ontology, agent_to_graph, tenant_uri, XB


def agent_registration_graph(agent: Any, *, tenant: Any = None) -> "Graph":
    """Project a registration payload onto the shared ``xb:Agent`` vocabulary.

    ``tenant`` is the organizational boundary the agent registers into (for
    example ``jacob-v-universe-org``). It is typed explicitly as ``xb:Tenant``
    so the shape's ``sh:class`` check does not depend on inference alone.
    """
    from rdflib.namespace import RDF

    _, agent_to_graph, tenant_uri, XB = _require_registration_ontology()
    graph = agent_to_graph(agent, tenant=tenant)
    if tenant is not None:
        graph.add((tenant_uri(tenant), RDF.type, XB.Tenant))
    return graph


def validate_agent_registration(
    agent: Any, *, tenant: Any = None, raise_on_fail: bool = False
) -> Any:
    """Validate one registration payload against the ``agent-registration`` shape.

    Returns the ontology ``ValidationResult``. With ``raise_on_fail`` a
    non-conforming payload raises ``AgentRegistrationInvalid`` carrying the
    SHACL reasons.
    """
    xo, _, _, _ = _require_registration_ontology()
    graph = agent_registration_graph(agent, tenant=tenant)
    result = xo.validate(graph, "agent-registration")
    if raise_on_fail and not result.conforms:
        raise AgentRegistrationInvalid(result)
    return result


def _bare_hash(value: str | None) -> str | None:
    """`sha256:<hex>` / `0x<hex>` -> bare hex (the shape's intentHash form)."""
    if not value:
        return None
    text = str(value).strip()
    for prefix in ("sha256:", "0x"):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


#: Bare Claude Code tool names -> consequence class, mirroring (not replacing)
#: bcc_middleware's authoritative intent_type map. Anything unlisted --
#: including MCP tools and other harnesses' names -- is `execute`, the most
#: restricted ordinary class. The server reclassifies from `intent_type`
#: regardless; this only keeps the client-side projection honest.
TOOL_ACTION_CLASSES: dict[str, str] = {
    "Read": "read",
    "Glob": "read",
    "Grep": "read",
    "LS": "read",
    "NotebookRead": "read",
    "Write": "draft",
    "Edit": "draft",
    "MultiEdit": "draft",
    "NotebookEdit": "draft",
    "TodoWrite": "draft",
    "AskUserQuestion": "escalate",
}


def classify_tool(tool_name: str | None) -> str:
    """Consequence class of a harness tool name; exact match, else `execute`."""
    if tool_name is None:
        return "execute"
    name = str(tool_name)
    if name.startswith("claude_tool:"):
        name = name.removeprefix("claude_tool:")
    return TOOL_ACTION_CLASSES.get(name, "execute")


def _proposal_id(invocation_id: str | None, tool_input_hash: str | None) -> str:
    if invocation_id:
        return str(invocation_id)
    bare = _bare_hash(tool_input_hash)
    return f"tool-{bare[:16]}" if bare else "tool-unknown"


def proposal_graph_from_hook(
    *,
    agent_did: str,
    tenant_id: str,
    tool_name: str | None = None,
    tool_input_hash: str | None = None,
    invocation_id: str | None = None,
    action_class: str | None = None,
    target: str | None = None,
    generated_at: Any = None,
) -> "Graph":
    """Project one pre-tool hook observation into an `xb:ActionProposal` graph."""
    _, proposal_to_graph, _ = _require_ontology()
    payload: dict[str, Any] = {
        "proposal_id": _proposal_id(invocation_id, tool_input_hash),
        "agent_did": agent_did,
        "tenant_id": tenant_id,
        "action_class": action_class or classify_tool(tool_name),
        "target": target or f"tool/{tool_name or 'unknown'}",
    }
    bare = _bare_hash(tool_input_hash)
    if bare:
        payload["intent_hash"] = bare
    if generated_at is not None:
        payload["generated_at"] = generated_at
    return proposal_to_graph(payload)


def guard_tool_call(**kwargs: Any) -> "Graph":
    """Build the proposal graph and run the closed shape over it.

    Raises `xibalba_ontology.GuardrailViolation` (the one error type) when the
    projection does not conform -- the harness bridge turns that into a deny
    before the tool executes. Returns the graph when it conforms.
    """
    xo, _, _ = _require_ontology()
    graph = proposal_graph_from_hook(**kwargs)
    xo.validate(graph, "action-proposal", raise_on_fail=True)
    return graph


def lineage_graph_from_hook(
    *,
    agent_did: str,
    tool_name: str | None = None,
    invocation_id: str | None = None,
    tool_input_hash: str | None = None,
    generated_at: Any = None,
) -> "Graph":
    """Post-tool PROV-O lineage: activity used the proposal, generated a result.

    Deliberately NOT `xb:Span` (see module docstring): no signature exists
    hook-side, and the graph must not claim one.
    """
    xo, _, proposal_uri = _require_ontology()
    from rdflib import Graph, Literal, URIRef
    from rdflib.namespace import RDF, XSD

    from xibalba_ontology.namespaces import PROV, XBI, XB, bind_all

    graph = Graph()
    bind_all(graph)

    pid = _proposal_id(invocation_id, tool_input_hash)
    proposal = proposal_uri({"proposal_id": pid})
    graph.add((proposal, RDF.type, XB.ActionProposal))
    bare = _bare_hash(tool_input_hash)
    if bare:
        graph.add((proposal, XB.intentHash, Literal(bare)))

    activity = XBI[f"tool-invocation/{pid}"]
    graph.add((activity, RDF.type, PROV.Activity))
    graph.add((activity, PROV.wasAssociatedWith, URIRef(str(agent_did))))
    graph.add((activity, PROV.used, proposal))

    result = XBI[f"tool-result/{pid}"]
    graph.add((result, RDF.type, PROV.Entity))
    graph.add((result, PROV.wasGeneratedBy, activity))

    stamp = generated_at
    if isinstance(stamp, str):
        stamp = stamp.replace("Z", "+00:00")
    if isinstance(stamp, str):
        try:
            stamp = datetime.fromisoformat(stamp)
        except ValueError:
            stamp = None
    if isinstance(stamp, datetime):
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        # prov:generatedAtTime belongs to the generated Entity, not the Activity.
        graph.add((result, PROV.generatedAtTime, Literal(stamp.isoformat(), datatype=XSD.dateTime)))

    return graph


__all__ = [
    "TOOL_ACTION_CLASSES",
    "AgentRegistrationInvalid",
    "Erc8004BindingInvalid",
    "agent_registration_graph",
    "classify_tool",
    "erc8004_binding_graph",
    "guard_tool_call",
    "lineage_graph_from_hook",
    "proposal_graph_from_hook",
    "validate_agent_registration",
    "validate_erc8004_binding",
]
