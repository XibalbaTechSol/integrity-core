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
    "classify_tool",
    "guard_tool_call",
    "lineage_graph_from_hook",
    "proposal_graph_from_hook",
]
