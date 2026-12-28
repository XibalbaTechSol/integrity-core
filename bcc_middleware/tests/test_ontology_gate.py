"""Ontology guardrail gate (app/ontology_gate.py, main.py step 4c).

Pins the gate's contract:

  * OFF by default; shadow/enforce refuse to start without tenant + snapshot;
  * the signed commitment projects to a conforming xb:ActionProposal;
  * a covering, in-tenant, unexpired grant + permitting zone allows;
  * a too-low grant denies ONTOLOGY_NOT_AUTHORIZED (agent-attributable);
  * a zone ceiling denies ONTOLOGY_ZONE_RESTRICTED (never attributable);
  * a missing/broken snapshot or unreadable zone denies ONTOLOGY_GATE_UNAVAILABLE
    in evaluate() -- fail-closed is the only posture;
  * in the pipeline, shadow records a would-deny and continues, enforce denies
    before policy evaluation.
"""

from __future__ import annotations

import pytest

import app.main as main_module
from app import ontology_gate
from app.config import Settings
from app.main import run_intercept
from app.merkle import MerkleBatcher
from app.quarantine import QuarantineStatus
from tests.helpers import make_commitment_model, new_agent, sign_commitment

TENANT = "t1"
GRANT_UNTIL = "2999-01-01T00:00:00+00:00"
RATIONALE = "A sufficiently long declared intent rationale."
ORACLE = "http://oracle.test"


def _snapshot(agent_id: str, *, granted_class: str = "Execute") -> str:
    inst = "https://ontology.xibalba.solutions/instances#"
    return f"""
@prefix xb:     <https://ontology.xibalba.solutions/ns#> .
@prefix xsd:    <http://www.w3.org/2001/XMLSchema#> .

<{agent_id}> a xb:Agent ;
    xb:currentDid "{agent_id}"^^xsd:string ;
    xb:didClass xb:DidClassKey ;
    xb:displayName "hermes" .

<{inst}tenant/{TENANT}> a xb:Tenant .

<{inst}membership/m1> a xb:FleetMembership ;
    xb:memberAgent <{agent_id}> ;
    xb:memberOf <{inst}tenant/{TENANT}> ;
    xb:registrationState xb:RegistrationStateRegistered ;
    xb:observedOn "oracle" .

<{inst}authority-grant/g1> a xb:AuthorityGrant ;
    xb:grantedBy <{inst}agent/owner> ;
    xb:grantedTo <{agent_id}> ;
    xb:grantsActionClass xb:{granted_class} ;
    xb:grantTenant <{inst}tenant/{TENANT}> ;
    xb:validFrom "2026-01-01T00:00:00+00:00"^^xsd:dateTime ;
    xb:validUntil "{GRANT_UNTIL}"^^xsd:dateTime .
"""


def _settings(grants_file: str, **extra) -> Settings:
    base = dict(
        ontology_gate_mode="enforce",
        ontology_tenant_id=TENANT,
        ontology_grants_file=grants_file,
        shadow_mode=False,
    )
    return Settings(**{**base, **extra})


def _agent_and_commitment(intent_type: str = "claude_tool:Bash", nonce: int = 1):
    agent_id, key = new_agent()
    payload = sign_commitment(
        key, agent_id=agent_id, intent_type=intent_type, nonce=nonce,
        intent_rationale=RATIONALE,
    )
    return agent_id, make_commitment_model(**payload)


# --------------------------------------------------------------------- settings


def test_gate_is_off_by_default(monkeypatch):
    for name in ("BCC_ONTOLOGY_GATE_MODE", "BCC_ONTOLOGY_TENANT_ID", "BCC_ONTOLOGY_GRANTS_FILE"):
        monkeypatch.delenv(name, raising=False)
    assert Settings().ontology_gate_mode == "off"


@pytest.mark.parametrize("kwargs", [
    {"ontology_gate_mode": "on"},
    {"ontology_gate_mode": "Enforce"},
    {"ontology_gate_mode": "enforce", "ontology_tenant_id": None, "ontology_grants_file": "/tmp/x.ttl"},
    {"ontology_gate_mode": "shadow", "ontology_tenant_id": TENANT, "ontology_grants_file": None},
])
def test_settings_reject_bad_or_incomplete_gate_config(kwargs):
    with pytest.raises(ValueError):
        Settings(**kwargs)


# --------------------------------------------------------------------- evaluate


def test_evaluate_allows_covering_grant_and_permitting_zone(tmp_path):
    agent_id, commitment = _agent_and_commitment()
    grants = tmp_path / "grants.ttl"
    grants.write_text(_snapshot(agent_id), encoding="utf-8")
    verdict = ontology_gate.evaluate(commitment, _settings(str(grants)), "green")
    assert verdict.allowed, verdict


def test_evaluate_denies_when_grant_rank_too_low(tmp_path):
    agent_id, commitment = _agent_and_commitment()
    grants = tmp_path / "grants.ttl"
    grants.write_text(_snapshot(agent_id, granted_class="Draft"), encoding="utf-8")
    verdict = ontology_gate.evaluate(commitment, _settings(str(grants)), "green")
    assert not verdict.allowed
    assert verdict.code == ontology_gate.REASON_NOT_AUTHORIZED
    assert verdict.attributable is True


def test_evaluate_denies_when_zone_ceiling_below_action(tmp_path):
    agent_id, commitment = _agent_and_commitment()
    grants = tmp_path / "grants.ttl"
    grants.write_text(_snapshot(agent_id), encoding="utf-8")
    verdict = ontology_gate.evaluate(commitment, _settings(str(grants)), "yellow")
    assert not verdict.allowed
    assert verdict.code == ontology_gate.REASON_ZONE_RESTRICTED
    assert verdict.attributable is False


def test_evaluate_unavailable_without_zone(tmp_path):
    agent_id, commitment = _agent_and_commitment()
    grants = tmp_path / "grants.ttl"
    grants.write_text(_snapshot(agent_id), encoding="utf-8")
    verdict = ontology_gate.evaluate(commitment, _settings(str(grants)), None)
    assert not verdict.allowed
    assert verdict.code == ontology_gate.REASON_UNAVAILABLE


def test_evaluate_unavailable_when_snapshot_missing(tmp_path):
    _, commitment = _agent_and_commitment()
    verdict = ontology_gate.evaluate(commitment, _settings(str(tmp_path / "nope.ttl")), "green")
    assert not verdict.allowed
    assert verdict.code == ontology_gate.REASON_UNAVAILABLE


def test_evaluate_unavailable_when_snapshot_broken(tmp_path):
    _, commitment = _agent_and_commitment()
    grants = tmp_path / "grants.ttl"
    grants.write_text("this is {{{ not turtle", encoding="utf-8")
    verdict = ontology_gate.evaluate(commitment, _settings(str(grants)), "green")
    assert not verdict.allowed
    assert verdict.code == ontology_gate.REASON_UNAVAILABLE


def test_evaluate_escalate_permitted_in_red_zone(tmp_path):
    agent_id, commitment = _agent_and_commitment(intent_type="claude_tool:AskUserQuestion")
    grants = tmp_path / "grants.ttl"
    grants.write_text(_snapshot(agent_id, granted_class="Read"), encoding="utf-8")
    verdict = ontology_gate.evaluate(commitment, _settings(str(grants)), "red")
    assert verdict.allowed, verdict


# --------------------------------------------------------------------- pipeline


class _Pipeline:
    """Real OPA + counting zone stub, mirroring test_ais_zone_gate.Pipeline."""

    def __init__(self, monkeypatch, opa_url: str, zone: str = "green") -> None:
        self.agent_id, self.key = new_agent()
        self.opa_url = opa_url
        self.zone = zone
        self.nonce = 0
        self.reports: list[dict] = []
        monkeypatch.setattr(main_module, "resolve_control_zone", lambda agent_id, oracle_url=None: self.zone)
        monkeypatch.setattr(main_module, "resolve_verification_tier", lambda agent_id, oracle_url=None: 1)
        monkeypatch.setattr(main_module, "check_quarantine_status", lambda settings, agent_id: (QuarantineStatus.CLEAR, ""))
        monkeypatch.setattr(main_module, "_report_decision_background", lambda settings, **kw: self.reports.append(kw))
        monkeypatch.setattr(main_module, "batcher", MerkleBatcher(batch_size=999))
        monkeypatch.setattr(main_module, "receipts", None)
        main_module.circuit_breaker.reset()
        main_module.nonce_store.reset()
        main_module.token_budget_enforcer.reset()

    def settings(self, grants_file: str, **extra) -> Settings:
        base = dict(
            opa_url=self.opa_url,
            oracle_url=ORACLE,
            merkle_batch_size=999,
            shadow_mode=False,
            quarantine_fail_closed_intents=frozenset(),
            spool_enabled=False,
            ontology_tenant_id=TENANT,
            ontology_grants_file=grants_file,
        )
        return Settings(**{**base, **extra})

    async def go(self, settings: Settings, intent_type: str = "claude_tool:Bash"):
        self.nonce += 1
        payload = sign_commitment(
            self.key, agent_id=self.agent_id, intent_type=intent_type, nonce=self.nonce,
            intent_rationale=RATIONALE,
        )
        payload["trace_id"] = "4bf92f3577b34da6a3ce929d0e0e4736"
        payload["span_id"] = "00f067aa0ba902b7"
        return await run_intercept(make_commitment_model(**payload), settings)


@pytest.fixture()
def pipeline(monkeypatch, real_opa_server):
    return _Pipeline(monkeypatch, real_opa_server)


async def test_pipeline_enforce_denies_before_policy(pipeline, tmp_path):
    grants = tmp_path / "grants.ttl"
    grants.write_text(_snapshot(pipeline.agent_id, granted_class="Draft"), encoding="utf-8")
    resp = await pipeline.go(pipeline.settings(str(grants), ontology_gate_mode="enforce"))
    assert resp.authorized is False
    assert resp.reason.startswith("ONTOLOGY_NOT_AUTHORIZED: ")


async def test_pipeline_shadow_records_would_deny_and_continues(pipeline, tmp_path):
    grants = tmp_path / "grants.ttl"
    grants.write_text(_snapshot(pipeline.agent_id, granted_class="Draft"), encoding="utf-8")
    resp = await pipeline.go(pipeline.settings(str(grants), ontology_gate_mode="shadow"))
    assert resp.authorized is True
    shadow = [r for r in pipeline.reports if r.get("decision") == "shadow_deny"]
    assert shadow and shadow[0]["reason_code"] == "ONTOLOGY_NOT_AUTHORIZED"


async def test_pipeline_enforce_allows_covering_grant(pipeline, tmp_path):
    grants = tmp_path / "grants.ttl"
    grants.write_text(_snapshot(pipeline.agent_id), encoding="utf-8")
    resp = await pipeline.go(pipeline.settings(str(grants), ontology_gate_mode="enforce"))
    assert resp.authorized is True, resp.reason
