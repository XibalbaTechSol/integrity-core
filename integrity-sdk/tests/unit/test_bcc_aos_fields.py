"""AOS-field resolution in build_bcc_commitment.

Regression coverage for the hook AOS-field mismatch: a thought present only
in the active AOS span context used to be applied after signing, to the
legacy `agent_thought` alias alone, leaving the canonical signed
`intent_rationale` null. The middleware schema then normalized the alias
into `intent_rationale`, so signature verification ran over bytes the signer
never signed. The AOS context must be resolved before signing, into the
canonical field, with `agent_thought` kept only as an equal-valued alias.
"""

from __future__ import annotations

import pytest

from integrity_sdk import bcc
from integrity_sdk.did import Keypair
from integrity_sdk.telemetry import aos_span

VERIFYING_CONTRACT = "0x111111111111111111111111111111111111111a"
THOUGHT = "The order looks valid; I will call the payment tool next."
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
SPAN_ID = "00f067aa0ba902b7"


def _build(keypair: Keypair, **kwargs):
    return bcc.build_bcc_commitment(
        agent_id=f"did:integrity:{keypair.did_fingerprint()}",
        intent_type="claude_tool:Bash",
        intent_payload={"command": "echo hi"},
        nonce=1,
        keypair=keypair,
        chain_id=31337,
        verifying_contract=VERIFYING_CONTRACT,
        timestamp_ms=1_800_000_000_000,
        **kwargs,
    )


@pytest.fixture
def aos_context_only(monkeypatch):
    """Thought/trace/span exist only in the AOS context, not as arguments."""
    monkeypatch.setattr(
        aos_span,
        "get_current_aos_context",
        lambda: {
            "trace_id": TRACE_ID,
            "span_id": SPAN_ID,
            "intent_rationale": THOUGHT,
            "agent_thought": THOUGHT,
        },
    )


def test_aos_context_only_thought_lands_in_signed_intent_rationale(aos_context_only):
    keypair = Keypair.generate()
    commitment = _build(keypair)

    assert commitment["intent_rationale"] == THOUGHT
    assert commitment["agent_thought"] == THOUGHT
    assert commitment["trace_id"] == TRACE_ID
    assert commitment["span_id"] == SPAN_ID
    assert bcc.verify_bcc_commitment(commitment, keypair.public_bytes())


def test_aos_context_thought_is_covered_by_the_signature(aos_context_only):
    keypair = Keypair.generate()
    commitment = _build(keypair)

    commitment["intent_rationale"] = "A different rationale the signer never declared."
    assert not bcc.verify_bcc_commitment(commitment, keypair.public_bytes())


def test_real_plan_span_thought_is_signed():
    # No test double for the context source: the thought is set through the
    # real aos_plan_span contextvar that get_current_aos_context reads.
    keypair = Keypair.generate()
    with aos_span.aos_plan_span(THOUGHT):
        commitment = _build(keypair)

    assert commitment["intent_rationale"] == THOUGHT
    assert commitment["agent_thought"] == THOUGHT
    assert bcc.verify_bcc_commitment(commitment, keypair.public_bytes())


def test_explicit_agent_thought_alias_is_retained_equal_valued():
    keypair = Keypair.generate()
    commitment = _build(keypair, agent_thought=THOUGHT)

    assert commitment["intent_rationale"] == THOUGHT
    assert commitment["agent_thought"] == THOUGHT
    assert bcc.verify_bcc_commitment(commitment, keypair.public_bytes())


def test_explicit_intent_rationale_populates_alias():
    keypair = Keypair.generate()
    commitment = _build(keypair, intent_rationale=THOUGHT)

    assert commitment["intent_rationale"] == THOUGHT
    assert commitment["agent_thought"] == THOUGHT
    assert bcc.verify_bcc_commitment(commitment, keypair.public_bytes())


def test_explicit_arguments_win_over_aos_context(aos_context_only):
    keypair = Keypair.generate()
    explicit = "Explicitly declared rationale for this exact action."
    commitment = _build(
        keypair,
        intent_rationale=explicit,
        trace_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        span_id="bbbbbbbbbbbbbbbb",
    )

    assert commitment["intent_rationale"] == explicit
    assert commitment["agent_thought"] == explicit
    assert commitment["trace_id"] == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert commitment["span_id"] == "bbbbbbbbbbbbbbbb"
    assert bcc.verify_bcc_commitment(commitment, keypair.public_bytes())
