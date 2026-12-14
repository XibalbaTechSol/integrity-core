"""Ontology guardrail gate (main.py step 4c): shape + truth before policy.

Wraps the shared `xibalba-ontology` package: the commitment is projected into
an `xb:ActionProposal` graph, validated against the closed action-proposal
SHACL shape, then checked against the SPARQL ASK preconditions
(`agent-registered`, `action-authorized`, `zone-permits-action`) over that
graph merged with an operator-supplied authority snapshot.

OFF by default (`BCC_ONTOLOGY_GATE_MODE`). Three inputs the gate cannot invent
are configuration, and enforce/shadow refuse to start without them:

  * `BCC_ONTOLOGY_TENANT_ID` -- this deployment's tenant (the authorization
    boundary grants are scoped to),
  * `BCC_ONTOLOGY_GRANTS_FILE` -- a TTL authority snapshot carrying
    `xb:AuthorityGrant` and `xb:FleetMembership` triples (produced from the
    fleet/oracle projection by ops; this service only reads it),
  * the control zone, read by the caller via `chain.resolve_control_zone`
    (the oracle is the only scorer; the gate never computes or self-reports
    one). An unreadable zone is UNAVAILABLE, never green.

Attribution (whether a denial trips the circuit breaker) follows the same
rules as the rest of the pipeline: an unauthorized action attempt is the
agent's violation; a shape failure in our own projection, a zone restriction,
and any unavailable input are not.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app import ais_zone

if TYPE_CHECKING:  # annotation only: Settings stays duck-typed across the gate
    from app.config import Settings
    from app.schemas import BCCCommitment

logger = logging.getLogger("bcc_middleware.ontology_gate")

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ENFORCE = "enforce"
MODES = (MODE_OFF, MODE_SHADOW, MODE_ENFORCE)

#: Denial reason codes (the `SOME_CODE: detail` shape every other step uses).
REASON_SHAPE_INVALID = "ONTOLOGY_SHAPE_INVALID"
REASON_NOT_AUTHORIZED = "ONTOLOGY_NOT_AUTHORIZED"
REASON_ZONE_RESTRICTED = "ONTOLOGY_ZONE_RESTRICTED"
REASON_UNAVAILABLE = "ONTOLOGY_GATE_UNAVAILABLE"

_ZONES = ("green", "yellow", "red")

# Authority snapshot cache: path -> (mtime_ns, size, graph | None, error | None).
# A parse failure is cached against the file's stamp so a broken snapshot
# denies (unavailable) without re-parsing -- and re-logging -- on every request.
_snapshot_cache: dict[str, tuple[int, int, Any, str | None]] = {}


@dataclass(frozen=True)
class GateVerdict:
    """One ontology-gate outcome: allow, or a denial with its attribution."""

    allowed: bool
    code: str = ""
    detail: str = ""
    attributable: bool = False

    def __bool__(self) -> bool:
        return self.allowed


def _unavailable(detail: str) -> GateVerdict:
    return GateVerdict(allowed=False, code=REASON_UNAVAILABLE, detail=detail)


def load_snapshot(path: str | None) -> tuple[Any, str | None]:
    """Load (and mtime-cache) the TTL authority snapshot. Returns (graph, error)."""
    if not path:
        return None, "no authority snapshot configured (BCC_ONTOLOGY_GRANTS_FILE)"
    try:
        stat = os.stat(path)
    except OSError as exc:
        return None, f"authority snapshot unreadable: {exc}"
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _snapshot_cache.get(path)
    if cached is not None and cached[:2] == stamp:
        return cached[2], cached[3]
    try:
        from rdflib import Graph

        graph = Graph()
        graph.parse(Path(path))
    except Exception as exc:  # a broken snapshot is unavailable, never an allow
        error = f"authority snapshot {path} does not parse: {type(exc).__name__}: {exc}"
        _snapshot_cache[path] = (*stamp, None, error)
        logger.error("ontology gate unavailable: %s", error)
        return None, error
    _snapshot_cache[path] = (*stamp, graph, None)
    logger.info("ontology gate: loaded authority snapshot %s (%d triples)", path, len(graph))
    return graph, None


def proposal_payload(commitment: "BCCCommitment", settings: "Settings", action_class: str) -> dict[str, Any]:
    """The adapter payload for one commitment. The commitment is signed, so
    every field here is authenticated by the time step 4c runs."""
    target = commitment.covered_entity_address or f"intent/{commitment.intent_type}"
    return {
        "proposal_id": commitment.invocation_id or f"bcc-{commitment.nonce}",
        "agent_did": commitment.agent_id,
        "tenant_id": settings.ontology_tenant_id,
        "action_class": action_class,
        # The shape requires a bare sha256 hex digest; the wire form is 0x-prefixed.
        "intent_hash": commitment.intended_state_hash.removeprefix("0x"),
        "signature": commitment.signature,
        # Adapter coercion accepts epoch milliseconds (the wire timestamp unit).
        "timestamp": commitment.timestamp,
        "target": target,
    }


def evaluate(commitment: "BCCCommitment", settings: "Settings", zone: str | None) -> GateVerdict:
    """Run shape + truth for one authenticated commitment. Never raises:
    every failure is a denial, attributed per the module docstring."""
    try:
        from xibalba_ontology import XB, guard
        from xibalba_ontology.adapters import proposal_to_graph, proposal_uri
    except ImportError as exc:  # deployed without the declared dependency
        return _unavailable(f"xibalba-ontology is not installed: {exc}")

    if zone not in _ZONES:
        return _unavailable("control zone unavailable from the oracle")

    snapshot, error = load_snapshot(settings.ontology_grants_file)
    if error is not None:
        return _unavailable(error)

    try:
        action_class = ais_zone.classify(commitment.intent_type, settings.ais_zone_action_classes)
        payload = proposal_payload(commitment, settings, action_class)
        graph = proposal_to_graph(payload)
        for triple in snapshot:
            graph.add(triple)
        from rdflib import URIRef

        zone_node = {"green": XB.GreenZone, "yellow": XB.YellowZone, "red": XB.RedZone}[zone]
        graph.add((URIRef(commitment.agent_id), XB.hasControlZone, zone_node))

        decision = guard(
            graph,
            shape="action-proposal",
            preconditions=["agent-registered", "action-authorized", "zone-permits-action"],
            bindings={"proposal": proposal_uri(payload)},
            now=datetime.now(timezone.utc).isoformat(),
        )
    except Exception as exc:  # projection/query failure denies; it never authorizes
        logger.error("ontology gate evaluation failed for %s: %s", commitment.agent_id, exc)
        return _unavailable(f"evaluation failed: {type(exc).__name__}: {exc}")

    if decision.allowed:
        return GateVerdict(allowed=True)

    reason = decision.reasons[0] if decision.reasons else {}
    detail = reason.get("message") or "denied by ontology gate without a specific reason"
    if decision.stage == "shape":
        return GateVerdict(False, REASON_SHAPE_INVALID, detail)
    if reason.get("unavailable"):
        return _unavailable(detail)
    if reason.get("shape") == "precondition:zone-permits-action":
        return GateVerdict(False, REASON_ZONE_RESTRICTED, detail)
    return GateVerdict(False, REASON_NOT_AUTHORIZED, detail, attributable=True)
