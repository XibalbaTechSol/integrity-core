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
    """An ERC-8004 passport binding does not match the v0.8 ``erc8004-binding`` shape."""

    def __init__(self, result: Any):
        self.result = result
        self.reasons: list[dict[str, str]] = result.reasons()
        detail = "; ".join(result.messages()) or "shape not satisfied"
        super().__init__(f"erc8004-binding: {detail}")

    def to_dict(self) -> dict[str, Any]:
        return {"conforms": False, "reasons": self.reasons}


#: Legacy Oracle/API binding-state aliases that the canonical adapter does
#: not name. Everything else (verified/pending/revoked, Binding*) is passed
#: through to ``erc8004_to_graph``, which owns the canonical mapping.
_BINDING_STATE_ALIASES: dict[str, str] = {
    "stale": "pending",
    "transfer_conflict": "revoked",
    "transferconflict": "revoked",
}

#: Legacy field names used by Oracle/API payloads, mapped onto the field
#: names the canonical ``erc8004_to_graph`` adapter reads.
_BINDING_FIELD_ALIASES: dict[str, str] = {
    "identity_registry_address": "registry",
    "registry_address": "registry",
    "agent_token_id": "token_id",
    "binding_status": "binding_state",
    "nft_owner_address": "nft_owner",
    "agent_wallet_address": "agent_wallet",
    "owner": "nft_owner",
    "wallet": "agent_wallet",
    "agent_uri": "registration_uri",
}


def erc8004_binding_graph(binding: Any, *, subject_did: str) -> "Graph":
    """Project an ERC-8004 passport record onto the v0.8 ``erc8004-binding`` vocabulary.

    Delegates to the canonical ``xibalba_ontology.adapters.erc8004_to_graph``
    (the passport is an ``xb:Erc8004Identity``/``xb:Identity`` credential bound
    by ``hasSubject`` to the durable subject -- an ``xb:Agent`` IS its
    ``xb:Subject``, so a DID subject is linked as the agent node itself).
    Legacy Oracle/API field/state aliases are normalised first so existing
    callers keep working; no local triple-building remains.
    """
    from collections.abc import Mapping

    if not isinstance(binding, Mapping):
        raise TypeError(f"ERC-8004 binding must be a mapping, got {type(binding).__name__}")

    try:
        from xibalba_ontology.adapters import erc8004_to_graph
    except ImportError as exc:
        raise ImportError(
            "ERC-8004 binding validation requires xibalba-ontology: "
            "pip install 'integrity-sdk[ontology]'"
        ) from exc

    normalized: dict[str, Any] = dict(binding)
    for legacy, canonical in _BINDING_FIELD_ALIASES.items():
        if legacy in normalized and canonical not in normalized:
            normalized[canonical] = normalized.pop(legacy)
        elif legacy in normalized:
            normalized.pop(legacy, None)
    for state_key in ("binding_state", "binding_status", "state"):
        raw = normalized.get(state_key)
        if isinstance(raw, str):
            normalized[state_key] = _BINDING_STATE_ALIASES.get(
                raw.strip().lower(), raw.strip()
            )
    return erc8004_to_graph(normalized, subject_did=subject_did)


def validate_erc8004_binding(
    binding: Any, *, subject_did: str, raise_on_fail: bool = False
) -> Any:
    """Validate one ERC-8004 passport binding against the v0.8 ``erc8004-binding`` shape."""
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

    v0.8: the agent-registration shape requires exactly one ``currentDid`` +
    display name and asserts NO tenant edge (``xb:did``/``xb:withinTenant``
    were removed). Tenancy is carried only by an ``xb:FleetMembership``
    (``memberOf`` + ``RegistrationStateRegistered``), emitted via the
    canonical ``membership_to_graph`` when ``tenant`` is given. The
    ``tenant=`` kwarg of ``agent_to_graph`` is accepted by the adapter but
    ignored, so it is not relied on for any tenant triple.
    """
    from rdflib.namespace import RDF

    _, agent_to_graph, tenant_uri, XB = _require_registration_ontology()
    graph = agent_to_graph(agent, tenant=tenant)
    if tenant is not None:
        from xibalba_ontology.adapters import membership_to_graph

        membership = membership_to_graph([agent], tenant=tenant, surface="local")
        for triple in membership:
            graph.add(triple)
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
