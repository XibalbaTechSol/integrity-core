"""Ontology hook projections: proposal shape gate + PROV-O lineage (opt-in)."""

from __future__ import annotations

import pytest

from integrity_sdk.harness_hooks import IntegrityHookAdapter
from integrity_sdk.ontology import (
    classify_tool,
    guard_tool_call,
    lineage_graph_from_hook,
    proposal_graph_from_hook,
)

DID = "did:integrity:" + "a" * 64
GOOD_HASH = "sha256:" + "c" * 64


def test_classify_tool_defaults_to_execute():
    assert classify_tool("Read") == "read"
    assert classify_tool("claude_tool:Edit") == "draft"
    assert classify_tool("AskUserQuestion") == "escalate"
    assert classify_tool("SomeMcpTool") == "execute"
    assert classify_tool(None) == "execute"


TENANT = "jacob-v-universe-org"


def test_agent_registration_conforms_with_tenant():
    from integrity_sdk.ontology import validate_agent_registration

    result = validate_agent_registration(
        {"did": DID, "display_name": "hermes", "tenant_id": TENANT}, tenant=TENANT
    )
    assert result.conforms, result.messages()
    assert result.shape == "agent-registration"


def test_agent_registration_rejects_missing_tenant_with_reasons():
    from integrity_sdk.ontology import AgentRegistrationInvalid, validate_agent_registration

    with pytest.raises(AgentRegistrationInvalid) as caught:
        validate_agent_registration(
            {"did": DID, "display_name": "hermes"}, raise_on_fail=True
        )
    assert caught.value.reasons
    assert any("tenant" in reason["message"].lower() for reason in caught.value.reasons)


def test_agent_registration_rejects_malformed_did():
    from integrity_sdk.ontology import AgentRegistrationInvalid, validate_agent_registration

    with pytest.raises(AgentRegistrationInvalid):
        validate_agent_registration(
            {"did": "did:integrity:not-a-did", "display_name": "hermes", "tenant_id": TENANT},
            tenant=TENANT,
            raise_on_fail=True,
        )


def test_proposal_graph_from_hook_conforms():
    import xibalba_ontology as xo

    graph = proposal_graph_from_hook(
        agent_did=DID, tenant_id="t1", tool_name="Bash",
        tool_input_hash=GOOD_HASH, invocation_id="inv1",
    )
    result = xo.validate(graph, "action-proposal")
    assert result.conforms, result.messages()


def test_guard_tool_call_raises_on_malformed_hash():
    import xibalba_ontology as xo

    with pytest.raises(xo.GuardrailViolation):
        guard_tool_call(
            agent_did=DID, tenant_id="t1", tool_name="Bash",
            tool_input_hash="sha256:not-hex", invocation_id="inv2",
        )


def test_guard_tool_call_raises_without_hash():
    import xibalba_ontology as xo

    with pytest.raises(xo.GuardrailViolation):
        guard_tool_call(
            agent_did=DID, tenant_id="t1", tool_name="Read",
            tool_input_hash=None, invocation_id="inv3",
        )


def test_lineage_graph_links_activity_proposal_result_without_fake_span():
    from rdflib.namespace import RDF

    from xibalba_ontology.namespaces import PROV, XB

    graph = lineage_graph_from_hook(
        agent_did=DID, tool_name="Bash", invocation_id="inv1",
        tool_input_hash=GOOD_HASH,
    )
    assert (None, RDF.type, PROV.Activity) in graph
    assert (None, RDF.type, XB.ActionProposal) in graph
    assert (None, PROV.wasGeneratedBy, None) in graph
    # No signature exists hook-side, so nothing may claim to be a signed span.
    assert (None, RDF.type, XB.Span) not in graph


class _FakeAgent:
    def __init__(self, did: str = DID):
        self.did = did
        self.calls: list[tuple[str, dict]] = []

    def tool_call(self, **fields):
        self.calls.append(("tool_call", fields))

    def tool_result(self, **fields):
        self.calls.append(("tool_result", fields))

    def emit(self, *args, **fields):
        self.calls.append(("emit", fields))

    def start_session(self, *args, **fields):
        pass

    def end_session(self, *args, **fields):
        pass

    def complete(self, **fields):
        pass

    def model_call(self, **fields):
        pass


def _payload(**overrides):
    base = {
        "session_id": "s1",
        "tool_name": "Bash",
        "tool_input": {"command": "ls"},
        "invocation_id": "inv1",
    }
    return {**base, **overrides}


def test_hook_adapter_validates_proposal_when_ontology_enabled():
    agent = _FakeAgent()
    adapter = IntegrityHookAdapter(agent, ontology_tenant_id="t1")
    outcome = adapter.ingest("pre_tool_call", _payload())
    assert outcome["recorded"] is True
    assert agent.calls and agent.calls[0][0] == "tool_call"


def test_hook_adapter_denies_malformed_proposal_when_enabled():
    import xibalba_ontology as xo

    agent = _FakeAgent()
    adapter = IntegrityHookAdapter(agent, ontology_tenant_id="t1")
    # args=None -> no intent hash -> closed shape rejects before the tool.
    with pytest.raises(xo.GuardrailViolation):
        adapter.ingest("pre_tool_call", _payload(tool_input=None))
    assert agent.calls == []


def test_hook_adapter_unmodified_when_ontology_disabled():
    agent = _FakeAgent()
    adapter = IntegrityHookAdapter(agent)
    outcome = adapter.ingest("pre_tool_call", _payload(tool_input=None))
    assert outcome["recorded"] is True
    assert agent.calls and agent.calls[0][0] == "tool_call"


def test_hook_adapter_sends_lineage_to_sink_post_tool():
    received = []
    agent = _FakeAgent()
    adapter = IntegrityHookAdapter(agent, lineage_sink=received.append)
    outcome = adapter.ingest(
        "post_tool_call",
        _payload(tool_output="done"),
    )
    assert outcome["recorded"] is True
    assert len(received) == 1
    from rdflib.namespace import RDF

    from xibalba_ontology.namespaces import PROV

    assert (None, RDF.type, PROV.Activity) in received[0]
