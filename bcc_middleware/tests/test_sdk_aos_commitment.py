"""Cross-package regression tests for the hook AOS-field mismatch.

integrity-sdk's build_bcc_commitment used to apply an AOS-context-only
thought after signing, to the legacy `agent_thought` alias alone, while the
signed canonical `intent_rationale` stayed null -- so this middleware's
schema normalization made verification run over bytes the signer never
signed. And hook_runner supplied no trace_id/span_id/rationale at all, so
the AOS gate denied every `claude_tool:` commitment. These tests build real
commitments with the real SDK/hook code and verify them against this
package's canonical bytes and real OPA gate.
"""

from __future__ import annotations

import json
import os

from fastapi.testclient import TestClient
from integrity_sdk import bcc, hook_runner
from integrity_sdk.did import Keypair
from integrity_sdk.telemetry.aos_span import aos_plan_span

import app.main as main_module
from app.canonical import canonical_commitment_bytes, verify_commitment_signature
from app.config import Settings
from app.config import settings as default_settings
from app.merkle import MerkleBatcher
from app.schemas import BCCCommitment

THOUGHT = "The order looks valid; I will call the payment tool next."
_PLACEHOLDER_VERIFYING_CONTRACT = "0x000000000000000000000000000000000000dEaD"


def _chain_id() -> int:
    return int(os.getenv("CHAIN_ID", "31337"))


def _verifying_contract() -> str:
    return (
        default_settings.contract_address("XibalbaAgentRegistry")
        or _PLACEHOLDER_VERIFYING_CONTRACT
    )


def test_aos_context_only_thought_verifies_against_canonical_bytes():
    keypair = Keypair.generate()
    with aos_plan_span(THOUGHT):
        payload = bcc.build_bcc_commitment(
            agent_id=f"did:integrity:{keypair.did_fingerprint()}",
            intent_type="claude_tool:Bash",
            intent_payload={"command": "echo hi"},
            nonce=1,
            keypair=keypair,
            chain_id=_chain_id(),
            verifying_contract=_verifying_contract(),
        )

    assert payload["intent_rationale"] == THOUGHT
    assert payload["agent_thought"] == THOUGHT

    commitment = BCCCommitment(**payload)
    canonical = json.loads(canonical_commitment_bytes(commitment))
    assert canonical["intent_rationale"] == THOUGHT
    verify_commitment_signature(commitment)  # must not raise


def test_hook_commitment_is_accepted_by_aos_gate(real_opa_server, tmp_path, monkeypatch):
    for var in (
        "HERMES_HOME",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "INTEGRITY_PROFILE_ROOT",
        "INTEGRITY_DID_HOME",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "did_home"))
    profile_root = tmp_path / "harness_root"
    profile_root.mkdir()

    captured = {}

    def capture_submit(commitment, url):
        captured["commitment"] = commitment
        return {"authorized": True, "reason": "captured for gate test"}

    monkeypatch.setattr(hook_runner.bcc, "submit_commitment", capture_submit)
    hook_runner.evaluate_pre_tool_use(
        {"tool_name": "Bash", "tool_input": {"command": "echo hi"}},
        gate="bcc",
        profile_root=profile_root,
        chain_id=_chain_id(),
        verifying_contract=_verifying_contract(),
    )
    payload = captured["commitment"]
    assert payload["trace_id"] and payload["span_id"]
    assert "Bash" in payload["intent_rationale"]
    assert payload["agent_thought"] == payload["intent_rationale"]

    # The exact commitment the hook produced, through the real HTTP endpoint
    # and real OPA evaluating policies/bcc.rego: no AOS_VIOLATION.
    test_settings = Settings(opa_url=real_opa_server, merkle_batch_size=999)
    monkeypatch.setattr(main_module, "default_settings", test_settings)
    monkeypatch.setattr(main_module, "batcher", MerkleBatcher(batch_size=999))
    main_module.circuit_breaker.reset()
    main_module.nonce_store.reset()

    resp = TestClient(main_module.app).post("/v1/bcc/intercept", json=payload)
    assert resp.status_code == 200
    assert resp.json()["authorized"] is True, resp.json()
