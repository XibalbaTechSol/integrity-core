"""Harness-neutral hook adapter.

Harnesses own callback registration and payload translation. This module owns the
shared lifecycle vocabulary, immutable SDK attribution, and bounded telemetry
fields so adapter behavior does not drift between Claude, Hermes, Codex, and Agy.
"""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Mapping

from .core.jcs import sha256_hex as _jcs_sha256_hex

if TYPE_CHECKING:  # annotation only: keeps normalize_hook free of the client/telemetry stack
    from .agent_runtime import IntegrityAgent


def _hash(value: Any) -> str | None:
    """`sha256:<hex>` over `value`'s RFC 8785 (JCS) canonical bytes (contract C1).

    `value` is an arbitrary harness-supplied payload (tool args/results are not
    guaranteed JSON-native), so it is round-tripped through
    `json.dumps(default=str)` first -- exactly what the previous ad-hoc encoding
    already did to tolerate non-JSON-native values -- to get a JSON-native
    structure before JCS canonicalizes it. This is telemetry-schema-visible:
    `tool_input_hash`/`result_hash` ride inside `telemetry.envelope`'s payload, so
    this changed value alongside that module's schema_version bump (1 -> 2).
    """
    if value is None:
        return None
    normalized = json.loads(json.dumps(value, default=str))
    return _jcs_sha256_hex(normalized)


def _hook_key(name: str) -> str:
    value = name.strip().replace("-", "_").replace(".", "_")
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return value.lower()


class IntegrityHookAdapter:
    """Translate a configured harness callback into SDK-owned telemetry.

    Ontology wiring is opt-in and off by default: pass `ontology_tenant_id`
    to validate every pre-tool proposal against the closed
    `xb:ActionProposal` shape (raising `GuardrailViolation` -- the harness
    bridge's deny signal -- before the tool runs), and `lineage_sink` to
    receive the post-tool PROV-O lineage graph. Without both, behavior is
    exactly the pre-ontology adapter.
    """

    def __init__(
        self,
        agent: IntegrityAgent,
        *,
        ontology_tenant_id: str | None = None,
        lineage_sink: Any = None,
    ):
        self.agent = agent
        self.ontology_tenant_id = ontology_tenant_id
        self.lineage_sink = lineage_sink

    @staticmethod
    def _session(payload: Mapping[str, Any]) -> str | None:
        value = next((payload.get(key) for key in
                      ("session_id", "sessionId", "conversation_id", "conversationId")
                      if payload.get(key)), None)
        return str(value) if value is not None else None

    def ingest(self, hook_name: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        data = dict(payload or {})
        session_id = self._session(data)
        if not session_id:
            return {"recorded": False, "reason": "missing session_id"}
        hook = _hook_key(hook_name)
        turn_id = data.get("turn_id", data.get("turnId"))
        invocation_id = data.get("invocation_id", data.get("invocationId", data.get("tool_call_id")))
        tool = data.get("tool_name", data.get("toolName"))
        if tool is None and isinstance(data.get("toolCall"), Mapping):
            tool = data["toolCall"].get("name")
        args = data.get("tool_input", data.get("toolInput", data.get("args")))
        result = data.get("tool_output", data.get("toolOutput", data.get("result")))
        fields = {
            "session_id": session_id,
            "turn_id": str(turn_id) if turn_id is not None else None,
            "invocation_id": str(invocation_id) if invocation_id is not None else None,
            "hook": hook_name,
            "status": data.get("status", data.get("outcome")),
            "tool_name": str(tool) if tool is not None else None,
            "tool_input_hash": _hash(args),
            "result_hash": _hash(result),
            "result_chars": len(result) if isinstance(result, str) else None,
            "error_present": bool(data.get("error") or hook in {"error", "on_tool_error", "api_request_error"}),
        }
        if hook in {"session_start", "on_session_start", "start"}:
            self.agent.start_session(session_id, emit=True, hook=hook_name)
        elif hook in {"session_end", "on_session_end", "end", "session_finalize", "on_session_finalize"}:
            self.agent.end_session(emit=True, **fields)
        elif hook in {"post_llm_call", "post_invocation", "complete", "stop"}:
            self.agent.complete(**fields)
        elif hook in {"pre_llm_call", "pre_invocation", "model_call"}:
            self.agent.model_call(**fields)
        elif hook in {"post_tool_call", "post_tool_use", "tool_result"}:
            if self.lineage_sink is not None:
                from .ontology import lineage_graph_from_hook

                self.lineage_sink(
                    lineage_graph_from_hook(
                        agent_did=str(getattr(self.agent, "did", "") or data.get("agent_did") or data.get("did") or ""),
                        tool_name=fields["tool_name"],
                        invocation_id=fields["invocation_id"],
                        tool_input_hash=fields["tool_input_hash"],
                    )
                )
            self.agent.tool_result(**fields)
        elif hook in {"pre_tool_call", "pre_tool_use", "tool_call"}:
            if self.ontology_tenant_id is not None:
                from .ontology import guard_tool_call

                agent_did = getattr(self.agent, "did", None) or data.get("agent_did") or data.get("did")
                if not agent_did:
                    raise ValueError(
                        "ontology validation requires the agent DID "
                        "(IntegrityAgent.did or payload agent_did/did)"
                    )
                guard_tool_call(
                    agent_did=str(agent_did),
                    tenant_id=self.ontology_tenant_id,
                    tool_name=fields["tool_name"],
                    tool_input_hash=fields["tool_input_hash"],
                    invocation_id=fields["invocation_id"],
                )
            self.agent.tool_call(**fields)
        else:
            self.agent.emit("hook_observed", **fields)
        return {"recorded": True, "session_id": session_id, "hook": hook_name}


def normalize_hook(hook_name: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Normalize common native harness field names without retaining raw payloads.

    This is the adapter boundary for harness bridges that write to another local
    destination. The returned mapping contains correlation and bounded metadata;
    callers must hash or discard raw tool arguments/results before persistence.
    """
    data = dict(payload or {})
    tool = data.get("toolCall") if isinstance(data.get("toolCall"), Mapping) else {}
    session = IntegrityHookAdapter._session(data)
    turn = data.get("turn_id", data.get("turnId", data.get("invocationNum")))
    invocation = data.get("invocation_id", data.get("invocationId", data.get("tool_call_id")))
    if invocation is None and data.get("stepIdx") is not None:
        invocation = f"step:{data['stepIdx']}"
    tool_name = data.get("tool_name", data.get("toolName", tool.get("name")))
    upstream_id = data.get("event_id", data.get("eventId"))
    if upstream_id is None:
        for key in ("stepIdx", "invocationNum", "executionNum"):
            if data.get(key) is not None:
                upstream_id = f"{key}:{data[key]}"
                break
    return {
        "hook": hook_name,
        "session_id": session,
        "turn_id": str(turn) if turn is not None else None,
        "invocation_id": str(invocation) if invocation is not None else None,
        "tool_call_id": str(data["tool_call_id"]) if data.get("tool_call_id") is not None else None,
        "tool_name": str(tool_name) if tool_name is not None else None,
        "event_id": str(upstream_id) if upstream_id is not None else None,
        "status": data.get("status", "error" if data.get("error") else None),
        "traceparent": data.get("traceparent"),
    }


__all__ = ["IntegrityHookAdapter", "normalize_hook"]
