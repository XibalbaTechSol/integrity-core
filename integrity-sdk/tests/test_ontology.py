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


def test_agent_registration_without_tenant_still_conforms_to_shape():
    # v0.8: the agent-registration shape asserts currentDid + displayName only;
    # tenancy is FleetMembership (checked by the agent-registered
    # precondition), not a tenant edge on the agent. Callers that require a
    # tenant (e.g. the Oracle gate) enforce that at their own layer.
    from integrity_sdk.ontology import agent_registration_graph, validate_agent_registration

    result = validate_agent_registration(
        {"did": DID, "display_name": "hermes"}, raise_on_fail=True
    )
    assert result.conforms, result.messages()
    graph = agent_registration_graph({"did": DID, "display_name": "hermes"})
    from xibalba_ontology.namespaces import XB

    assert (None, XB.currentDid, None) in graph
    assert (None, XB.did, None) not in graph
    assert (None, XB.withinTenant, None) not in graph


def test_agent_registration_with_tenant_emits_canonical_fleet_membership():
    from integrity_sdk.ontology import agent_registration_graph

    graph = agent_registration_graph(
        {"did": DID, "display_name": "hermes"}, tenant=TENANT
    )
    from xibalba_ontology.namespaces import XB

    assert (None, XB.memberOf, None) in graph
    assert (None, XB.registrationState, XB.RegistrationStateRegistered) in graph
    assert (None, XB.withinTenant, None) not in graph
    assert (None, XB.did, None) not in graph


def test_agent_registration_rejects_malformed_did():
    from integrity_sdk.ontology import AgentRegistrationInvalid, validate_agent_registration

    with pytest.raises(AgentRegistrationInvalid):
        validate_agent_registration(
            {"did": "did:integrity:not-a-did", "display_name": "hermes", "tenant_id": TENANT},
            tenant=TENANT,
            raise_on_fail=True,
        )


def test_erc8004_binding_conforms_when_verified_with_timestamp():
    from integrity_sdk.ontology import validate_erc8004_binding

    result = validate_erc8004_binding(
        {
            "chain_id": 84532,
            "identity_registry_address": "0x8004A818BFB912233c491871b3d84c89A494BD9e",
            "agent_token_id": "11428",
            "binding_status": "verified",
            "verified_at": "2026-12-19T21:24:26.810847Z",
            "nft_owner_address": "0x3a2eb29da70fac3222acd703bebdc6241854eeed",
            "agent_wallet_address": "0x3a2eb29da70fac3222acd703bebdc6241854eeed",
            "registration_uri": "https://agent.xibalba.solutions/reg.json",
            "registration_sha256": "c" * 64,
        },
        subject_did="did:integrity:agent:g6r7tjfcwabqa4wgt6w5gdgxtu",
    )
    assert result.conforms, result.messages()
    assert result.shape == "erc8004-binding"


@pytest.mark.parametrize("state", ["pending", "revoked"])
def test_erc8004_binding_allows_pending_and_revoked_without_verified_at(state: str):
    from integrity_sdk.ontology import validate_erc8004_binding

    result = validate_erc8004_binding(
        {
            "chain_id": 84532,
            "registry": "0x8004A818BFB912233c491871b3d84c89A494BD9e",
            "token_id": 11428,
            "binding_state": state,
        },
        subject_did="did:integrity:agent:g6r7tjfcwabqa4wgt6w5gdgxtu",
    )
    assert result.conforms, result.messages()


def test_erc8004_binding_rejects_verified_without_verified_at():
    from integrity_sdk.ontology import Erc8004BindingInvalid, validate_erc8004_binding

    with pytest.raises(Erc8004BindingInvalid) as caught:
        validate_erc8004_binding(
            {
                "chain_id": 84532,
                "registry": "0x8004A818BFB912233c491871b3d84c89A494BD9e",
                "token_id": 11428,
                "binding_state": "BindingVerified",
            },
            subject_did="did:integrity:agent:g6r7tjfcwabqa4wgt6w5gdgxtu",
            raise_on_fail=True,
        )
    assert any("verified" in r["message"].lower() for r in caught.value.reasons)


def test_erc8004_binding_rejects_bad_registry_address():
    from integrity_sdk.ontology import Erc8004BindingInvalid, validate_erc8004_binding

    with pytest.raises(Erc8004BindingInvalid):
        validate_erc8004_binding(
            {
                "chain_id": 84532,
                "registry": "not-an-address",
                "token_id": 11428,
                "binding_state": "pending",
            },
            subject_did="did:integrity:agent:g6r7tjfcwabqa4wgt6w5gdgxtu",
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
