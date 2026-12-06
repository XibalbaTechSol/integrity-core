"""1:1 port of Rust unit tests for pure domain modules:
config, phi, identity, span_schema, trace_tree, vc, derive, erc8004, anchor_coverage, attestation.
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import cbor2
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from integrity_oracle import (
    anchor_coverage,
    attestation,
    config,
    derive,
    erc8004,
    identity,
    phi,
    span_schema,
    trace_tree,
    vc,
)
from integrity_oracle.crypto import canonical_json_bytes
from integrity_oracle.crypto.ed25519 import decode_multibase_ed25519_pubkey
from integrity_oracle.scoring import AisWeights, ZonePolicy, ZonePolicyMode

REPO_ROOT = Path(__file__).resolve().parents[3]
ORACLE_DIR = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# config.py tests
# ---------------------------------------------------------------------------


def test_zone_policy_defaults_to_per_tier_and_blank_settings_are_unset() -> None:
    policy = config.parse_ais_zone_policy(None, "  ", None, "")
    assert policy == ZonePolicy.default()
    assert policy.mode == ZonePolicyMode.PER_TIER


def test_zone_policy_mode_and_numbers_are_operator_settable() -> None:
    policy = config.parse_ais_zone_policy(
        "relative",
        "100,200,250, 300,400,500, 500,700,800, 600,800,900",
        "0.5,0.8,0.85",
        "700,880,900",
    )
    assert policy.mode == ZonePolicyMode.RELATIVE
    assert policy.per_tier[1].green == 400.0
    assert policy.thresholds_for_tier(1).green == 480.0
    assert policy.absolute.yellow == 700.0


def test_zone_policy_that_cannot_work_stops_startup() -> None:
    with pytest.raises(ValueError):
        config.parse_ais_zone_policy("strict", None, None, None)
    with pytest.raises(ValueError):
        config.parse_ais_zone_policy(None, "225,270,276", None, None)
    with pytest.raises(ValueError):
        config.parse_ais_zone_policy(None, None, "0.9,0.8,0.95", None)
    with pytest.raises(ValueError):
        config.parse_ais_zone_policy(None, None, "0.75,0.9,1.2", None)
    with pytest.raises(ValueError):
        config.parse_ais_zone_policy(
            "relative",
            "225,400,400, 450,540,552, 637.5,765,782, 750,900,920",
            None,
            None,
        )


def test_blank_oracle_api_key_is_treated_as_unset() -> None:
    assert config.parse_optional_api_key(None) is None
    assert config.parse_optional_api_key("") is None
    assert config.parse_optional_api_key("   ") is None
    assert config.parse_optional_api_key(" k3y ") == "k3y"


def test_ais_weights_parsing() -> None:
    assert config.parse_ais_weights(None) == AisWeights.default()
    with pytest.raises(ValueError):
        config.parse_ais_weights("0.5,0.5,0.5,0.5")
    w = config.parse_ais_weights("0.4,0.3,0.2,0.1")
    assert w.w_entropy == 0.4


def test_kyc_provider_keys_parsing() -> None:
    key = "11" * 32
    parsed = config.parse_kyc_provider_keys(f"open-kyc={key}")
    assert parsed["open-kyc"] == bytes([0x11] * 32)
    with pytest.raises(ValueError):
        config.parse_kyc_provider_keys("Open KYC=00")
    with pytest.raises(ValueError):
        config.parse_kyc_provider_keys("open-kyc=abcd")


# ---------------------------------------------------------------------------
# phi.py tests
# ---------------------------------------------------------------------------


def test_phi_patterns_and_json_walking() -> None:
    assert phi.scan_text("patient ssn is 123-45-6789") == ["SSN"]
    assert phi.scan_text("contact jane.doe@example.com now") == ["EMAIL"]
    assert "CREDIT_CARD" in phi.scan_text("card 4111111111111111 on file")
    assert phi.scan_text(
        "-----BEGIN RSA PRIVATE KEY-----\nMIIB...\n-----END RSA PRIVATE KEY-----"
    ) == ["PRIVATE_KEY"]
    assert phi.scan_text("token sk-abcdefghijklmnopqrstuvwx used") == ["API_KEY"]
    assert phi.scan_text("key AKIAABCDEFGHIJKLMNOP leaked") == ["API_KEY"]
    assert phi.scan_text("Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345") == ["API_KEY"]
    assert phi.scan_text("call me at 555-123-4567") == ["PHONE"]
    assert phi.scan_text("MRN: A1234567") == ["MRN"]
    for cat in ("SSN", "CREDIT_CARD", "EMAIL", "PHONE", "MRN", "API_KEY", "PRIVATE_KEY"):
        assert phi.scan_text(f"the value was [REDACTED:{cat}] in the transcript") == []
    assert phi.scan_text("the agent called search_web with query weather") == []

    found: list[str] = []
    phi.scan_json_value([{"trace_id": 4111111111111111, "nonce": 42, "note": "fine"}], found)
    assert found == []

    found = []
    phi.scan_json_value(
        [{"name": "llm_call", "attributes": {"completion": "my email is a@b.com"}}], found
    )
    assert found == ["EMAIL"]


def test_phi_backstop_modes() -> None:
    hits = ["SSN", "SSN", "EMAIL"]
    with pytest.raises(phi.PhiBackstopRejected) as exc_info:
        phi.apply_backstop(config.PhiBackstopMode.REJECT, hits)
    assert exc_info.value.categories == ["EMAIL", "SSN"]

    assert phi.apply_backstop(config.PhiBackstopMode.FLAG, hits) == ["EMAIL", "SSN"]
    assert phi.apply_backstop(config.PhiBackstopMode.OFF, hits) is None
    for mode in config.PhiBackstopMode:
        assert phi.apply_backstop(mode, []) is None

    cfg = config.Config.from_env_for_test("http://localhost:8545", "postgres://x", "redis://x")
    assert cfg.phi_backstop_mode == config.PhiBackstopMode.REJECT


# ---------------------------------------------------------------------------
# identity.py tests
# ---------------------------------------------------------------------------


def test_identity_strips_prohibited_and_preserves_agent_id() -> None:
    attrs = {
        "integrity.agent.id": "did:integrity:abc",
        "user.email": "alice@example.com",
        "user": {"name": "Alice", "tier": "pro"},
        "process.environment_variable.SECRET": "xyz",
        "gen_ai.prompt": "secret prompt",
        "model": "gpt-4o",
    }
    removed = identity.sanitize_attributes(attrs)
    assert attrs["integrity.agent.id"] == "did:integrity:abc"
    assert attrs["model"] == "gpt-4o"
    assert "user.email" not in attrs
    assert "user" not in attrs
    assert "process.environment_variable.SECRET" not in attrs
    assert "gen_ai.prompt" not in attrs
    assert attrs[identity.STRIPPED_KEYS_ATTRIBUTE] == removed
    assert "user.email" in removed
    assert "gen_ai.prompt" in removed


# ---------------------------------------------------------------------------
# span_schema.py tests
# ---------------------------------------------------------------------------


def test_span_schema_validation() -> None:
    span_schema.validate_batch([])
    span_schema.validate_batch(
        [{"metadata": {"text_output": "hello", "token_usage": {"total_tokens": 10}}}]
    )
    span_schema.validate_batch([{"entropy": 0.5, "grounding": 1.0}])
    span_schema.validate_batch(
        [{"metadata": {"custom": {"trace_source": "langchain", "retries": 2, "cached": True}}}]
    )
    span_schema.validate_batch(
        [{"metadata": {"covered_entity_address": "0x1234567890123456789012345678901234567890"}}]
    )

    for bad in (
        [{"entropy": 1.5}],
        [{"unexpected_field": "value"}],
        [{"metadata": {"secret_backdoor": "value"}}],
        [{"metadata": {"custom": {"nested": {"a": 1}}}}],
        [{"metadata": {"custom": {f"k{i}": i for i in range(span_schema.MAX_CUSTOM_PROPERTIES + 1)}}}],
        [{"metadata": {"text_output": "a" * (span_schema.MAX_TEXT_OUTPUT_BYTES + 1)}}],
        [{"metadata": {"token_usage": {"total_tokens": -5}}}],
        [{"metadata": {"covered_entity_address": "not-an-address"}}],
        [{}] * (span_schema.MAX_SPANS_PER_BATCH + 1),
        [{"metadata": {"flagged": "yes"}}],
    ):
        with pytest.raises(span_schema.SchemaViolation):
            span_schema.validate_batch(bad)


# ---------------------------------------------------------------------------
# trace_tree.py tests
# ---------------------------------------------------------------------------


def _make_span(span_id: str, parent: str | None, name: str, offset_secs: int) -> trace_tree.OtelSpanRow:
    base = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
    return trace_tree.OtelSpanRow(
        id=uuid4(),
        agent_id="did:integrity:test",
        trace_id="trace-1",
        span_id=span_id,
        parent_span_id=parent,
        name=name,
        kind="SPAN_KIND_INTERNAL",
        status_code="STATUS_CODE_OK",
        start_time=base + timedelta(seconds=offset_secs),
        end_time=base + timedelta(seconds=offset_secs + 1),
        attributes={},
        created_at=base,
    )


def test_trace_tree_nesting_ordering_cycles_and_depth_truncation() -> None:
    res = trace_tree.build_tree([_make_span("a", None, "root", 0)])
    assert len(res.roots) == 1 and res.roots[0].span_id == "a" and not res.truncated

    # Out-of-order nesting
    res = trace_tree.build_tree(
        [_make_span("b", "a", "child", 1), _make_span("a", None, "root", 0)]
    )
    assert len(res.roots) == 1 and res.roots[0].children[0].span_id == "b"

    # Dangling parent becomes root
    res = trace_tree.build_tree([_make_span("a", "does-not-exist", "orphan", 0)])
    assert len(res.roots) == 1 and res.roots[0].span_id == "a"

    # 2-cycle excluded without infinite loop
    res = trace_tree.build_tree(
        [_make_span("a", "b", "a", 0), _make_span("b", "a", "b", 1)]
    )
    assert res.roots == [] and not res.truncated

    # Children sorted by start_time
    res = trace_tree.build_tree(
        [
            _make_span("a", None, "root", 0),
            _make_span("c", "a", "third", 3),
            _make_span("b", "a", "second", 1),
        ]
    )
    assert [c.span_id for c in res.roots[0].children] == ["b", "c"]

    # Deep chain beyond MAX_TREE_DEPTH is truncated safely
    deep = [_make_span("s0", None, "root", 0)] + [
        _make_span(f"s{i}", f"s{i - 1}", "link", i)
        for i in range(1, trace_tree.MAX_TREE_DEPTH + 11)
    ]
    res = trace_tree.build_tree(deep)
    assert len(res.roots) == 1 and res.truncated


# ---------------------------------------------------------------------------
# derive.py tests (including shared token-accounting conformance vectors)
# ---------------------------------------------------------------------------


def test_token_accounting_matches_shared_conformance_vectors() -> None:
    doc = json.loads((REPO_ROOT / "spec" / "token-accounting" / "vectors.json").read_text())
    vectors = doc["vectors"]
    assert len(vectors) > 0
    for v in vectors:
        actual = derive.entry_token_total(v["entry"])
        assert actual == int(v["expected"]), f"{v['name']}: {v.get('why', '')}"


def test_derive_signals_and_adversarial_robustness() -> None:
    assert derive.lexical_stability_score("the the the the the") == 1.0
    assert abs(derive.lexical_stability_score("the quick brown fox jumps over lazy dog")) < 1e-9
    assert abs(
        derive.lexical_stability_score("the cat sat on the mat the cat ran") - 0.06405530255413405
    ) < 1e-9
    assert derive.lexical_stability_score("") == 1.0
    assert derive.lexical_stability_score("hello") == 1.0

    for marker in ("I'm not sure", "I don't know", "let me hallucinate", "I'm not certain"):
        assert derive.keyword_grounding_score(marker) == 0.40
    assert derive.keyword_grounding_score("the answer is 42") == 0.95
    assert derive.keyword_grounding_score("I'M NOT SURE about this") == 0.40

    assert abs(
        derive.derive_sacrifice([{"metadata": {"token_usage": {"total_tokens": 50000}}}]) - 1.0
    ) < 1e-9

    signals = derive.recompute(
        [{"metadata": {"text_output": "grounded answer", "token_usage": {"total_tokens": 50000}}}]
    )
    assert signals.sacrifice == 0.0
    assert signals.sacrifice_proxy == 1.0
    assert not signals.sacrifice_observed

    assert derive.derive_entropy([]) == 0.0
    assert derive.derive_grounding([]) == 0.0
    assert derive.self_reported_compliance([]) == 0.0

    malformed = [
        {"metadata": {"text_output": 12345}},
        {"metadata": None},
        {},
        "not even an object",
        {"metadata": {"token_usage": "not a dict"}},
        None,
        42,
    ]
    assert derive.derive_entropy(malformed) == 0.0
    assert derive.derive_grounding(malformed) == 0.0
    assert derive.derive_sacrifice(malformed) == 0.0
    assert derive.self_reported_compliance(malformed) == 1.0
    assert derive.entry_covered_entity_address(malformed) is None


# ---------------------------------------------------------------------------
# erc8004.py tests
# ---------------------------------------------------------------------------


def test_erc8004_validation() -> None:
    raw = (
        b'{"type":"https://eips.ethereum.org/EIPS/eip-8004#registration-v1",'
        b'"name":"Xibalba","description":"Agent","image":"ipfs://image",'
        b'"services":[{"name":"DID","endpoint":"did:integrity:xibalba"},'
        b'{"name":"A2A","endpoint":"https://agent.example/.well-known/agent-card.json","version":"0.3.0"}],'
        b'"x402Support":true,"active":true,'
        b'"registrations":[{"agentId":7,"agentRegistry":"eip155:84532:0x8004"}]}'
    )
    verified = erc8004.validate_registration(
        raw, "did:integrity:xibalba", "eip155:84532:0x8004", "7"
    )
    assert verified.x402_support is True
    assert verified.a2a_version == "0.3.0"
    assert (
        erc8004.caip10(84532, "0x8004A818BFB912233c491871b3d84c89A494BD9e")
        == "eip155:84532:0x8004a818bfb912233c491871b3d84c89a494bd9e"
    )

    no_backlink = (
        b'{"type":"https://eips.ethereum.org/EIPS/eip-8004#registration-v1",'
        b'"name":"Xibalba","description":"Agent","image":"ipfs://image",'
        b'"services":[],"x402Support":false,"active":true,'
        b'"registrations":[{"agentId":"7","agentRegistry":"eip155:84532:0x8004"}]}'
    )
    with pytest.raises(ValueError):
        erc8004.validate_registration(
            no_backlink, "did:integrity:xibalba", "eip155:84532:0x8004", "7"
        )


# ---------------------------------------------------------------------------
# anchor_coverage.py tests
# ---------------------------------------------------------------------------


def test_anchor_coverage_evaluation_and_penalty() -> None:
    now = datetime.now(UTC)
    period_start = now - timedelta(days=30)

    assert anchor_coverage.evaluate(0, period_start, None).status == anchor_coverage.AnchorCoverageStatus.NO_ACTIVITY
    cur = anchor_coverage.evaluate(42, period_start, (3, int(now.timestamp())))
    assert cur.status == anchor_coverage.AnchorCoverageStatus.CURRENT
    assert cur.last_anchored_epoch == 3

    stale = anchor_coverage.evaluate(42, period_start, (1, int((now - timedelta(days=45)).timestamp())))
    assert stale.status == anchor_coverage.AnchorCoverageStatus.STALE

    never = anchor_coverage.evaluate(10, period_start, (0, 0))
    assert never.status == anchor_coverage.AnchorCoverageStatus.STALE
    assert never.last_anchored_at is None
    assert never.last_anchored_epoch is None

    assert anchor_coverage.apply_stale_penalty(800.0, stale, 0) == 800.0
    assert anchor_coverage.apply_stale_penalty(800.0, stale, 2500) == 600.0
    assert anchor_coverage.apply_stale_penalty(800.0, stale, 20000) == 0.0
    assert anchor_coverage.apply_stale_penalty(800.0, cur, 2500) == 800.0


# ---------------------------------------------------------------------------
# vc.py tests
# ---------------------------------------------------------------------------


def test_vc_issuance_produces_verifiable_ed25519_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VC_ALLOW_DEVELOPMENT_ISSUER", "true")
    monkeypatch.delenv("VC_ISSUER_SEED", raising=False)
    cred = vc.issue_vc("did:integrity:subject123", 920, 3)
    assert cred["credentialSubject"]["trust_level"] == "AAA"
    proof = cred.pop("proof")
    assert proof["type"] == "Ed25519Signature2020"
    issuer_mb = cred["issuer"].split("did:key:")[1]
    vk = Ed25519PublicKey.from_public_bytes(decode_multibase_ed25519_pubkey(issuer_mb))
    jws = proof["jws"]
    sig = base64.urlsafe_b64decode(jws + "=" * (-len(jws) % 4))
    vk.verify(sig, canonical_json_bytes(cred))


# ---------------------------------------------------------------------------
# attestation.py tests (real captured AWS Nitro Enclave fixture)
# ---------------------------------------------------------------------------

NITRO_FIXTURE = REPO_ROOT / "integrity-sdk" / "tests" / "fixtures" / "aws_nitro_document.cbor"
NITRO_ROOT_PEM = ORACLE_DIR / "backend" / "trust_roots" / "aws_nitro_root_g1.pem"


def test_verifies_real_captured_nitro_document() -> None:
    doc = NITRO_FIXTURE.read_bytes()
    root_pem = NITRO_ROOT_PEM.read_text()
    out = attestation.verify_nitro_attestation(doc, root_pem, enforce_validity_period=False)
    assert out.signature_valid, out.errors
    assert out.root_pinned, out.errors
    assert out.chain_valid, out.errors
    assert out.valid, out.errors
    assert out.module_id is not None
    assert len(out.pcrs) > 0


def test_rejects_tampered_nitro_signature() -> None:
    doc = NITRO_FIXTURE.read_bytes()
    root_pem = NITRO_ROOT_PEM.read_text()
    arr = cbor2.loads(doc)
    sig = bytearray(arr[3])
    sig[0] ^= 0xFF
    arr[3] = bytes(sig)
    out = attestation.verify_nitro_attestation(
        cbor2.dumps(arr), root_pem, enforce_validity_period=False
    )
    assert not out.signature_valid
    assert not out.valid


def test_rejects_unrooted_nitro_chain() -> None:
    doc = NITRO_FIXTURE.read_bytes()
    root_pem = NITRO_ROOT_PEM.read_text()
    arr = cbor2.loads(doc)
    payload = cbor2.loads(arr[2])
    payload["cabundle"] = [payload["certificate"]]
    arr[2] = cbor2.dumps(payload)
    out = attestation.verify_nitro_attestation(
        cbor2.dumps(arr), root_pem, enforce_validity_period=False
    )
    assert not out.root_pinned
    assert not out.valid


def test_expired_nitro_certs_fail_when_validity_enforced() -> None:
    doc = NITRO_FIXTURE.read_bytes()
    root_pem = NITRO_ROOT_PEM.read_text()
    out = attestation.verify_nitro_attestation(doc, root_pem, enforce_validity_period=True)
    assert not out.valid
    assert any("validity period" in e for e in out.errors)
