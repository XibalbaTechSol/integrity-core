"""1:1 port of `integrity-oracle/scoring-core/src/lib.rs` unit & golden-vector tests."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path

import pytest

from integrity_oracle.scoring import (
    MAX_COMPONENT_SCORE,
    REWARD_PROFILE_ADDITIVE_V1,
    REWARD_PROFILE_MULTIPLICATIVE,
    ZK_BOOST_FACTOR,
    ZONE_POLICY_PER_TIER,
    AisBreakdown,
    AisComponentInputs,
    AisEngine,
    AisFloors,
    AisWeights,
    RewardProfile,
    ZonePolicy,
    ZonePolicyMode,
    ZoneThresholds,
    multiplicative_reward,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
ZONE_VECTORS_PATH = REPO_ROOT / "spec" / "ais-api" / "v1" / "zone-vectors.json"
REWARD_VECTORS_PATH = REPO_ROOT / "spec" / "ais-api" / "v1" / "reward-vectors.json"
VECTOR_TOL = 1e-9


def component_inputs_yielding(
    entropy: float,
    grounding: float,
    sacrifice: float,
    compliance: float,
    engine: AisEngine,
) -> AisComponentInputs:
    lo, hi = 0.0, 1e6
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if engine.calculate_entropy_score(mid) > entropy:
            lo = mid
        else:
            hi = mid
    variance = (lo + hi) / 2.0

    lo, hi = 0.0, 1e6
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if engine.calculate_sacrifice_score(mid) < sacrifice:
            lo = mid
        else:
            hi = mid
    hours = (lo + hi) / 2.0

    return AisComponentInputs(
        performance_variance=variance,
        hgi_raw=grounding / MAX_COMPONENT_SCORE,
        gpu_hours_verified=hours,
        penalty_ratio=1.0 - (compliance / MAX_COMPONENT_SCORE),
        zk_verified_event_ratio=0.0,
    )


def _thresholds_of(v: list[float]) -> ZoneThresholds:
    return ZoneThresholds(yellow=float(v[0]), green=float(v[1]), recovery=float(v[2]))


def _policy_of(v: dict, mode: str) -> ZonePolicy:
    pt = v["per_tier"]
    return ZonePolicy(
        mode=ZonePolicyMode.parse(mode),
        per_tier=(
            _thresholds_of(pt[0]),
            _thresholds_of(pt[1]),
            _thresholds_of(pt[2]),
            _thresholds_of(pt[3]),
        ),
        relative=_thresholds_of(v["relative"]),
        absolute=_thresholds_of(v["absolute"]),
    )


def test_without_compliance_renormalizes_the_other_three() -> None:
    w = AisWeights.default().without_compliance()
    assert w.w_compliance == 0.0
    assert abs(w.w_entropy - 0.375) < 1e-12
    assert abs(w.w_grounding - 0.375) < 1e-12
    assert abs(w.w_sacrifice - 0.25) < 1e-12
    w.validate()


def test_unobserved_compliance_does_not_annihilate_or_shrink_a_perfect_score() -> None:
    inputs = AisComponentInputs(
        performance_variance=0.0,
        hgi_raw=1.0,
        gpu_hours_verified=999.0,
        penalty_ratio=1.0,
        zk_verified_event_ratio=0.0,
    )
    observed = AisEngine.new(AisWeights.default()).score(inputs)
    assert observed.ais_base == 0.0
    engine = AisEngine.new(AisWeights.default().without_compliance())
    unobserved = engine.score(inputs)
    assert abs(unobserved.ais_base - 1000.0) < 1e-6


def test_renormalized_drops_unobserved_sacrifice_and_compliance() -> None:
    w = AisWeights.default().renormalized(False, False)
    assert w.w_sacrifice == 0.0
    assert w.w_compliance == 0.0
    assert abs(w.w_entropy - 0.5) < 1e-12
    assert abs(w.w_grounding - 0.5) < 1e-12
    w.validate()


def test_renormalized_with_everything_observed_is_the_configured_profile() -> None:
    assert AisWeights.default().renormalized(True, True) == AisWeights.default()


def test_without_compliance_is_renormalized_with_sacrifice_observed() -> None:
    assert AisWeights.default().without_compliance() == AisWeights.default().renormalized(
        False, True
    )


def test_unobserved_sacrifice_does_not_annihilate_ais() -> None:
    inputs = AisComponentInputs(
        performance_variance=0.0,
        hgi_raw=1.0,
        gpu_hours_verified=0.0,
        penalty_ratio=0.0,
        zk_verified_event_ratio=0.0,
    )
    configured = AisEngine.new(AisWeights.default()).score(inputs)
    assert configured.ais_base == 0.0
    engine = AisEngine.new(AisWeights.default().renormalized(False, False))
    unobserved = engine.score(inputs)
    assert abs(unobserved.ais_base - 1000.0) < 1e-6


def test_renormalized_refuses_when_only_unobserved_axes_carry_weight() -> None:
    w = AisWeights(w_entropy=0.0, w_grounding=0.0, w_sacrifice=0.5, w_compliance=0.5)
    with pytest.raises(ValueError):
        w.renormalized(False, False)
    w.renormalized(True, False)


def test_without_compliance_refuses_a_compliance_only_profile() -> None:
    w = AisWeights(w_entropy=0.0, w_grounding=0.0, w_sacrifice=0.0, w_compliance=1.0)
    with pytest.raises(ValueError):
        w.without_compliance()


def test_default_weights_sum_to_one() -> None:
    AisWeights.default().validate()


def test_rejects_weights_that_dont_sum_to_one() -> None:
    bad = AisWeights(w_entropy=0.5, w_grounding=0.5, w_sacrifice=0.5, w_compliance=0.5)
    with pytest.raises(ValueError):
        bad.validate()
    with pytest.raises(ValueError):
        AisEngine.new(bad)


def test_rejects_negative_weights() -> None:
    bad = AisWeights(w_entropy=-0.1, w_grounding=0.4, w_sacrifice=0.4, w_compliance=0.3)
    with pytest.raises(ValueError):
        bad.validate()


def test_rejects_non_finite_weights_and_floors() -> None:
    with pytest.raises(ValueError):
        replace(AisWeights.default(), w_entropy=math.nan).validate()
    with pytest.raises(ValueError):
        replace(AisFloors.default(), entropy=math.inf).validate()


def test_non_finite_inputs_fail_closed_or_saturate_by_direction() -> None:
    engine = AisEngine.default()
    assert engine.calculate_entropy_score(math.nan) == 0.0
    assert engine.calculate_grounding_score(math.nan) == 0.0
    assert engine.calculate_grounding_score(math.inf) == MAX_COMPONENT_SCORE
    assert engine.calculate_sacrifice_score(math.nan) == 0.0
    assert engine.calculate_sacrifice_score(math.inf) == MAX_COMPONENT_SCORE
    assert engine.calculate_compliance_score(math.nan) == 0.0


def test_breakdown_exposes_distinct_base_boosted_and_capped_values() -> None:
    inputs = AisComponentInputs(
        performance_variance=0.2,
        hgi_raw=0.8,
        gpu_hours_verified=500.0,
        penalty_ratio=0.1,
        zk_verified_event_ratio=1.0,
    )
    b = AisEngine.default().score_with_tier(inputs, 1)
    assert b.ais_base < b.ais_post_boost
    assert b.ais == min(b.ais_post_boost, 600.0)
    assert b.tier_ceiling == 600.0


def test_worst_case_agent_scores_near_zero() -> None:
    engine = AisEngine.default()
    inputs = AisComponentInputs(
        performance_variance=100.0,
        hgi_raw=0.0,
        gpu_hours_verified=0.0,
        penalty_ratio=1.0,
        zk_verified_event_ratio=0.0,
    )
    breakdown = engine.score(inputs)
    assert breakdown.ais < 1.0


def test_best_case_agent_without_zk_scores_near_max_unboosted() -> None:
    engine = AisEngine.default()
    inputs = AisComponentInputs(
        performance_variance=0.0,
        hgi_raw=1.0,
        gpu_hours_verified=1000.0,
        penalty_ratio=0.0,
        zk_verified_event_ratio=0.0,
    )
    breakdown = engine.score(inputs)
    assert abs(breakdown.ais - 1000.0) < 1.0
    assert breakdown.zk_boost == 1.0


def test_zk_boost_multiplies_final_score_by_exactly_1_15() -> None:
    engine = AisEngine.default()
    base_inputs = AisComponentInputs(
        performance_variance=0.2,
        hgi_raw=0.8,
        gpu_hours_verified=500.0,
        penalty_ratio=0.1,
        zk_verified_event_ratio=0.0,
    )
    boosted_inputs = replace(base_inputs, zk_verified_event_ratio=1.0)
    unboosted = engine.score(base_inputs)
    boosted = engine.score(boosted_inputs)
    assert abs(boosted.ais - unboosted.ais * ZK_BOOST_FACTOR) < 1e-9


def test_zk_boost_is_proportional_to_verified_event_coverage() -> None:
    engine = AisEngine.default()
    base_inputs = AisComponentInputs(
        performance_variance=0.1,
        hgi_raw=0.8,
        gpu_hours_verified=100.0,
        penalty_ratio=0.0,
        zk_verified_event_ratio=0.0,
    )
    unverified = engine.score(base_inputs)
    half_verified = engine.score(replace(base_inputs, zk_verified_event_ratio=0.5))
    fully_verified = engine.score(replace(base_inputs, zk_verified_event_ratio=1.0))

    assert abs(half_verified.zk_boost - 1.075) < 1e-9
    assert abs(fully_verified.zk_boost - 1.15) < 1e-9
    assert abs(half_verified.ais - unverified.ais * 1.075) < 1e-9
    assert half_verified.ais < fully_verified.ais


def test_compliance_score_is_linear_inverse_of_penalty_ratio() -> None:
    engine = AisEngine.default()
    assert engine.calculate_compliance_score(0.0) == 1000.0
    assert engine.calculate_compliance_score(1.0) == 0.0
    assert engine.calculate_compliance_score(0.25) == 750.0
    assert engine.calculate_compliance_score(-0.5) == 1000.0
    assert engine.calculate_compliance_score(1.5) == 0.0


def test_sacrifice_score_saturates_at_1000_verified_hours() -> None:
    engine = AisEngine.default()
    at_ceiling = engine.calculate_sacrifice_score(1000.0)
    past_ceiling = engine.calculate_sacrifice_score(50_000.0)
    assert abs(at_ceiling - 1000.0) < 1.0
    assert abs(past_ceiling - 1000.0) < 1.0
    assert engine.calculate_sacrifice_score(0.0) < at_ceiling


def test_verification_ladder_tier_ceilings_enforced() -> None:
    engine = AisEngine.default()
    perfect_inputs = AisComponentInputs(
        performance_variance=0.0,
        hgi_raw=1.0,
        gpu_hours_verified=1000.0,
        penalty_ratio=0.0,
        zk_verified_event_ratio=0.0,
    )
    assert engine.score_with_tier(perfect_inputs, 0).ais == 300.0
    assert engine.score_with_tier(perfect_inputs, 1).ais == 600.0
    assert engine.score_with_tier(perfect_inputs, 2).ais == 850.0
    assert abs(engine.score_with_tier(perfect_inputs, 3).ais - 1000.0) < 1e-6

    boosted = replace(perfect_inputs, zk_verified_event_ratio=1.0)
    assert engine.score_with_tier(boosted, 3).ais == 1000.0
    assert engine.score_with_tier(perfect_inputs, -1).ais == 300.0


def test_ais_uses_geometric_not_arithmetic_mean_on_unequal_components() -> None:
    engine = AisEngine.new(AisWeights.default())
    w = AisWeights.default()
    geometric = (
        (800.0**w.w_entropy)
        * (600.0**w.w_grounding)
        * (400.0**w.w_sacrifice)
        * (900.0**w.w_compliance)
    )
    arithmetic = (
        800.0 * w.w_entropy
        + 600.0 * w.w_grounding
        + 400.0 * w.w_sacrifice
        + 900.0 * w.w_compliance
    )
    assert abs(geometric - arithmetic) > 5.0
    scored = engine.score(component_inputs_yielding(800.0, 600.0, 400.0, 900.0, engine))
    assert abs(scored.ais - geometric) < 1.0


def test_any_single_zero_component_annihilates_ais() -> None:
    engine = AisEngine.new(AisWeights.default())
    inputs = AisComponentInputs(
        performance_variance=0.0,
        hgi_raw=1.0,
        gpu_hours_verified=0.0,
        penalty_ratio=0.0,
        zk_verified_event_ratio=0.0,
    )
    scored = engine.score(inputs)
    assert scored.s_sacrifice == 0.0
    assert scored.s_entropy > 999.0 and scored.s_grounding > 999.0 and scored.s_compliance > 999.0
    assert scored.ais == 0.0


def test_constraint_score_uses_pre_boost_value_unlike_ais() -> None:
    engine = AisEngine.default()
    inputs = component_inputs_yielding(800.0, 800.0, 800.0, 800.0, engine)
    boosted = replace(inputs, zk_verified_event_ratio=1.0)
    unboosted = engine.score(inputs)
    boosted_score = engine.score(boosted)
    assert boosted_score.ais > unboosted.ais
    assert abs(boosted_score.constraint_score - unboosted.constraint_score) < 1e-9


def test_constraint_score_is_clamped_to_unit_interval_even_when_boosted_ais_exceeds_1000() -> None:
    engine = AisEngine.default()
    inputs = AisComponentInputs(
        performance_variance=0.0,
        hgi_raw=1.0,
        gpu_hours_verified=1000.0,
        penalty_ratio=0.0,
        zk_verified_event_ratio=1.0,
    )
    breakdown = engine.score(inputs)
    assert breakdown.ais > 1000.0
    assert 0.0 <= breakdown.constraint_score <= 1.0
    assert abs(breakdown.constraint_score - 1.0) < 1e-9


def test_constraint_score_respects_the_verification_tier_ceiling_same_as_ais() -> None:
    engine = AisEngine.default()
    perfect_inputs = AisComponentInputs(
        performance_variance=0.0,
        hgi_raw=1.0,
        gpu_hours_verified=1000.0,
        penalty_ratio=0.0,
        zk_verified_event_ratio=0.0,
    )
    tier1 = engine.score_with_tier(perfect_inputs, 1)
    assert tier1.ais == 600.0
    assert abs(tier1.constraint_score - 0.6) < 1e-9


def test_shadow_gate_passes_when_every_component_clears_its_floor() -> None:
    engine = AisEngine.default()
    inputs = component_inputs_yielding(268.45, 950.17, 861.34, 1000.0, engine)
    breakdown = engine.score(inputs)
    assert breakdown.gate_entropy_pass
    assert breakdown.gate_grounding_pass
    assert breakdown.gate_compliance_pass
    assert breakdown.gate_would_pass


def test_shadow_gate_fails_on_a_single_sub_floor_component_without_affecting_ais() -> None:
    engine = AisEngine.default()
    inputs = component_inputs_yielding(50.0, 900.0, 900.0, 900.0, engine)
    breakdown = engine.score(inputs)
    assert not breakdown.gate_entropy_pass
    assert breakdown.gate_grounding_pass
    assert breakdown.gate_compliance_pass
    assert not breakdown.gate_would_pass
    assert breakdown.ais > 0.0
    assert breakdown.constraint_score > 0.0


def test_shadow_gate_has_no_sacrifice_floor_by_design() -> None:
    engine = AisEngine.default()
    inputs = component_inputs_yielding(900.0, 900.0, 0.0, 900.0, engine)
    breakdown = engine.score(inputs)
    assert breakdown.gate_entropy_pass
    assert breakdown.gate_grounding_pass
    assert breakdown.gate_compliance_pass
    assert breakdown.gate_would_pass
    assert breakdown.ais == 0.0


def test_with_floors_allows_operator_supplied_thresholds() -> None:
    custom = AisFloors(entropy=0.0, grounding=0.0, compliance=0.0)
    engine = AisEngine.with_floors(AisWeights.default(), custom)
    inputs = component_inputs_yielding(50.0, 50.0, 50.0, 50.0, engine)
    assert engine.score(inputs).gate_would_pass


def test_legacy_additive_closed_loop_reward_enforces_hysteresis_and_compliance_gating() -> None:
    engine = AisEngine.default()
    high = engine.score_with_tier(component_inputs_yielding(950.0, 950.0, 950.0, 950.0, engine), 3)
    eval_good = engine.evaluate_closed_loop_reward_with_profile(
        high, 900.0, "green", 1.0, 0, False, RewardProfile.ADDITIVE_V1
    )
    assert eval_good.control_zone == "green"
    assert not eval_good.gated_by_compliance
    assert eval_good.r_total > 1.40
    assert eval_good.epoch_yield_multiplier > 0.60

    mid_high = engine.score_with_tier(
        component_inputs_yielding(910.0, 910.0, 910.0, 910.0, engine), 3
    )
    eval_hyst = engine.evaluate_closed_loop_reward(mid_high, 850.0, "yellow", 1.0, 0, False)
    assert eval_hyst.control_zone == "yellow"

    zero_comp = engine.score_with_tier(
        component_inputs_yielding(950.0, 950.0, 950.0, 0.0, engine), 3
    )
    eval_bad = engine.evaluate_closed_loop_reward_with_profile(
        zero_comp, 950.0, "green", 5.0, 1, False, RewardProfile.ADDITIVE_V1
    )
    assert eval_bad.control_zone == "red"
    assert eval_bad.gated_by_compliance
    assert eval_bad.r_task_effective == 0.0
    assert eval_bad.r_total < -1.0
    assert eval_bad.epoch_yield_multiplier == 0.0


def test_the_default_zone_policy_matches_the_shared_vector_file() -> None:
    v = json.loads(ZONE_VECTORS_PATH.read_text())
    default = ZonePolicy.default()
    assert default.mode.mode_name() == v["default_mode"]
    assert default == _policy_of(v["policies"]["default"], ZONE_POLICY_PER_TIER)
    default.validate()
    for tier, ceiling in enumerate(v["tier_ceilings"]):
        assert AisEngine.ceiling_for_tier(tier) == float(ceiling)


def test_control_zone_matches_shared_golden_vectors() -> None:
    v = json.loads(ZONE_VECTORS_PATH.read_text())
    cases = v["zone_vectors"]
    assert len(cases) >= 40
    for case in cases:
        policy = _policy_of(v["policies"][case["policy"]], case["mode"])
        policy.validate()
        tier = int(case["tier"])
        score = float(case["score"])
        prev = case["prev_zone"]
        interlock = bool(case["interlock"])
        want = case["expected"]

        got = policy.thresholds_for_tier(tier).control_zone(score, prev, interlock)
        assert got == want, case["name"]

        engine = AisEngine.default().with_zone_policy(policy)
        breakdown = engine.score(component_inputs_yielding(900.0, 900.0, 900.0, 900.0, engine))
        breakdown.ais = score
        breakdown.tier_ceiling = AisEngine.ceiling_for_tier(tier)
        eval_res = engine.evaluate_closed_loop_reward(breakdown, score, prev, 1.0, 0, interlock)
        assert eval_res.control_zone == want, f"{case['name']} (via engine)"
        assert eval_res.zone_policy == case["mode"]
        assert eval_res.zone_thresholds == policy.thresholds_for_tier(tier)


def test_a_non_finite_score_or_ceiling_never_reads_as_green() -> None:
    policy = ZonePolicy.default()
    for score in (math.nan, math.inf, -math.inf):
        assert policy.thresholds_for_tier(3).control_zone(score, None, False) == "red"
    for ceiling in (math.nan, -1.0, 0.0, 299.0):
        assert policy.thresholds_for_ceiling(ceiling) == policy.per_tier[0]
    assert policy.thresholds_for_ceiling(700.0) == policy.per_tier[1]
    assert policy.thresholds_for_ceiling(math.inf) == policy.per_tier[3]


def test_zone_policy_validation_refuses_inverted_and_unreachable_thresholds() -> None:
    ok = ZonePolicy.default()
    inverted = replace(ok, absolute=ZoneThresholds(yellow=900.0, green=750.0, recovery=920.0))
    with pytest.raises(ValueError):
        inverted.validate()
    pt_bad = list(ok.per_tier)
    pt_bad[0] = ZoneThresholds(yellow=225.0, green=301.0, recovery=301.0)
    with pytest.raises(ValueError):
        replace(ok, per_tier=tuple(pt_bad)).validate()  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        replace(ok, relative=ZoneThresholds(yellow=0.75, green=0.9, recovery=1.01)).validate()
    pt_nan = list(ok.per_tier)
    pt_nan[2] = replace(pt_nan[2], yellow=math.nan)
    with pytest.raises(ValueError):
        replace(ok, per_tier=tuple(pt_nan)).validate()  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        AisEngine.default().with_zone_policy(inverted)
    with pytest.raises(ValueError):
        ZonePolicyMode.parse("strict")


def test_reward_profile_names_and_default_weights_match_shared_vector_file() -> None:
    v = json.loads(REWARD_VECTORS_PATH.read_text())
    assert v["reward_profile"] == REWARD_PROFILE_MULTIPLICATIVE
    assert v["legacy_reward_profile"] == REWARD_PROFILE_ADDITIVE_V1
    assert RewardProfile.default() == RewardProfile.MULTIPLICATIVE
    w = AisWeights.default()
    assert w.w_entropy == float(v["ais_weights"]["entropy"])
    assert w.w_grounding == float(v["ais_weights"]["grounding"])
    assert w.w_sacrifice == float(v["ais_weights"]["sacrifice"])
    assert w.w_compliance == float(v["ais_weights"]["compliance"])


def test_ais_matches_shared_golden_vectors() -> None:
    v = json.loads(REWARD_VECTORS_PATH.read_text())
    engine = AisEngine.default()
    for vec in v["ais_vectors"]:
        inputs = AisComponentInputs(
            performance_variance=float(vec["performance_variance"]),
            hgi_raw=float(vec["grounding_ratio"]),
            gpu_hours_verified=float(vec["contribution"]),
            penalty_ratio=float(vec["penalty_ratio"]),
            zk_verified_event_ratio=float(vec["zk_coverage_ratio"]),
        )
        got = engine.score_with_tier(inputs, int(vec["did_tier"])).ais
        want = float(vec["expected_ais"])
        assert abs(got - want) < VECTOR_TOL, f"ais vector {vec}: got {got}, want {want}"


def test_multiplicative_reward_matches_shared_golden_vectors() -> None:
    v = json.loads(REWARD_VECTORS_PATH.read_text())
    for vec in v["reward_vectors"]:
        got = multiplicative_reward(
            float(vec["r_task"]),
            float(vec["ais"]),
            float(vec["cost_penalty"]),
            bool(vec["gated"]),
        )
        want = float(vec["expected_r_total"])
        assert abs(got - want) < VECTOR_TOL, f"{vec['name']}: got {got}, want {want}"


def test_multiplicative_reward_is_non_negative_monotonic_and_zero_without_integrity() -> None:
    for r_task in (-3.0, 0.0, 0.4, 7.0):
        previous = -math.inf
        for step in range(21):
            r = multiplicative_reward(r_task, step * 50.0, 0.0, False)
            assert r >= 0.0
            assert r >= previous
            previous = r
    for ais in (0.0, -5.0, math.nan, -math.inf):
        assert multiplicative_reward(1e9, ais, 0.0, False) == 0.0


def test_integrity_cannot_be_swamped_by_task_reward() -> None:
    engine = AisEngine.default()
    v = json.loads(REWARD_VECTORS_PATH.read_text())
    a = v["ordering_vector"]["a"]
    b = v["ordering_vector"]["b"]

    def eval_case(case: dict, profile: RewardProfile):
        base = engine.score(component_inputs_yielding(900.0, 900.0, 900.0, 1000.0, engine))
        bd = AisBreakdown(
            s_entropy=base.s_entropy,
            s_grounding=base.s_grounding,
            s_sacrifice=base.s_sacrifice,
            s_compliance=1000.0,
            zk_boost=base.zk_boost,
            ais_base=base.ais_base,
            ais_post_boost=base.ais_post_boost,
            ais=float(case["ais"]),
            tier_ceiling=base.tier_ceiling,
            constraint_score=base.constraint_score,
            gate_entropy_pass=base.gate_entropy_pass,
            gate_grounding_pass=base.gate_grounding_pass,
            gate_compliance_pass=base.gate_compliance_pass,
            gate_would_pass=base.gate_would_pass,
        )
        return engine.evaluate_closed_loop_reward_with_profile(
            bd, 1000.0, None, float(case["r_task"]), 0, False, profile
        )

    ra = eval_case(a, RewardProfile.MULTIPLICATIVE)
    rb = eval_case(b, RewardProfile.MULTIPLICATIVE)
    assert abs(ra.r_total - float(a["v2"])) < VECTOR_TOL
    assert abs(rb.r_total - float(b["v2"])) < VECTOR_TOL
    assert rb.r_total > ra.r_total
    assert ra.reward_profile == REWARD_PROFILE_MULTIPLICATIVE
    assert ra.ais_term == 0.0
    assert ra.potential_shaping == 0.0
    assert ra.violation_penalty == 0.0

    la = eval_case(a, RewardProfile.ADDITIVE_V1)
    lb = eval_case(b, RewardProfile.ADDITIVE_V1)
    assert abs(la.r_total - float(a["v1"])) < VECTOR_TOL
    assert abs(lb.r_total - float(b["v1"])) < VECTOR_TOL
    assert la.r_total > lb.r_total
    assert la.reward_profile == REWARD_PROFILE_ADDITIVE_V1


def test_default_closed_loop_reward_is_multiplicative_and_zero_when_gated() -> None:
    engine = AisEngine.default()
    high = engine.score_with_tier(component_inputs_yielding(950.0, 950.0, 950.0, 950.0, engine), 3)
    good = engine.evaluate_closed_loop_reward(high, 900.0, "green", 2.0, 0, False)
    assert good.reward_profile == REWARD_PROFILE_MULTIPLICATIVE
    assert abs(good.r_total - 2.0 * high.ais / 1000.0) < VECTOR_TOL

    denied = engine.evaluate_closed_loop_reward(high, 900.0, "green", 2.0, 1, False)
    assert denied.gated_by_compliance
    assert denied.r_total == 0.0

    interlocked = engine.evaluate_closed_loop_reward(high, 900.0, "green", 2.0, 0, True)
    assert interlocked.r_total == 0.0
    assert interlocked.control_zone == "red"
