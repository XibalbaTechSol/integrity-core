"""Agent Integrity Score (AIS) formula — 1:1 port of `integrity-oracle/scoring-core/src/lib.rs`.

Formula (docs/INTERFACE_CONTRACT.md §4.3):

    AIS = (S_entropy^wE * S_grounding^wG * S_sacrifice^wS * S_compliance^wC) * ZK_boost

Weighted geometric mean with default weights wE=0.30, wG=0.30, wS=0.20, wC=0.20.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum

MAX_COMPONENT_SCORE: float = 1000.0
AIS_PROFILE_VERSION: str = "ais/v1-geometric-2"

REWARD_PROFILE_MULTIPLICATIVE: str = "ais-reward/v2-multiplicative-1"
REWARD_PROFILE_ADDITIVE_V1: str = "ais-reward/v1-additive-1"

DEFAULT_REPORTING_PERIOD_DAYS: int = 30

ZK_BOOST_FACTOR: float = 1.15
_NO_ZK_BOOST_FACTOR: float = 1.0

ZONE_POLICY_PER_TIER: str = "per_tier"
ZONE_POLICY_RELATIVE: str = "relative"
ZONE_POLICY_ABSOLUTE: str = "absolute"


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


class RewardProfile(Enum):
    MULTIPLICATIVE = REWARD_PROFILE_MULTIPLICATIVE
    ADDITIVE_V1 = REWARD_PROFILE_ADDITIVE_V1

    @classmethod
    def default(cls) -> RewardProfile:
        return cls.MULTIPLICATIVE

    def profile_name(self) -> str:
        return self.value


def multiplicative_reward(
    r_task: float,
    ais: float,
    cost_penalty: float,
    gated: bool,
) -> float:
    """`max(0, r_task - max(0, cost_penalty)) * clamp(ais, 0, 1000) / 1000`;
    `0.0` when gated or any input is non-finite.

    Pinned across Rust, Python, and Cortex by `spec/ais-api/v1/reward-vectors.json`.
    """
    if (
        gated
        or not math.isfinite(ais)
        or not math.isfinite(r_task)
        or not math.isfinite(cost_penalty)
    ):
        return 0.0
    net_task = max(0.0, r_task - max(0.0, cost_penalty))
    return net_task * (_clamp(ais, 0.0, MAX_COMPONENT_SCORE) / MAX_COMPONENT_SCORE)


@dataclass(frozen=True)
class AisWeights:
    w_entropy: float = 0.30
    w_grounding: float = 0.30
    w_sacrifice: float = 0.20
    w_compliance: float = 0.20

    @classmethod
    def default(cls) -> AisWeights:
        return cls()

    def validate(self) -> None:
        vals = (self.w_entropy, self.w_grounding, self.w_sacrifice, self.w_compliance)
        if any(not math.isfinite(w) for w in vals):
            raise ValueError("AIS weights must be finite")
        total = sum(vals)
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"AIS weights must sum to 1.0, got {total}")
        if any(w < 0.0 or w > 1.0 for w in vals):
            raise ValueError("AIS weights must be non-negative")

    def renormalized(
        self,
        compliance_observed: bool,
        sacrifice_observed: bool,
    ) -> AisWeights:
        w_sacrifice = self.w_sacrifice if sacrifice_observed else 0.0
        w_compliance = self.w_compliance if compliance_observed else 0.0
        rest = self.w_entropy + self.w_grounding + w_sacrifice + w_compliance
        if not math.isfinite(rest) or rest <= 0.0:
            raise ValueError("no observed AIS weight to renormalize onto")
        w = AisWeights(
            w_entropy=self.w_entropy / rest,
            w_grounding=self.w_grounding / rest,
            w_sacrifice=w_sacrifice / rest,
            w_compliance=w_compliance / rest,
        )
        w.validate()
        return w

    def without_compliance(self) -> AisWeights:
        return self.renormalized(compliance_observed=False, sacrifice_observed=True)


@dataclass(frozen=True)
class AisComponentInputs:
    performance_variance: float
    hgi_raw: float
    gpu_hours_verified: float
    penalty_ratio: float
    zk_verified_event_ratio: float


@dataclass
class AisBreakdown:
    s_entropy: float
    s_grounding: float
    s_sacrifice: float
    s_compliance: float
    zk_boost: float
    ais_base: float
    ais_post_boost: float
    ais: float
    tier_ceiling: float
    constraint_score: float
    gate_entropy_pass: bool
    gate_grounding_pass: bool
    gate_compliance_pass: bool
    gate_would_pass: bool


@dataclass(frozen=True)
class AisFloors:
    entropy: float = 100.0
    grounding: float = 200.0
    compliance: float = 400.0

    @classmethod
    def default(cls) -> AisFloors:
        return cls()

    def validate(self) -> None:
        for v in (self.entropy, self.grounding, self.compliance):
            if not math.isfinite(v) or v < 0.0 or v > MAX_COMPONENT_SCORE:
                raise ValueError("AIS floors must be finite values in [0, 1000]")


@dataclass(frozen=True)
class ZoneThresholds:
    yellow: float
    green: float
    recovery: float

    def validate(self, max_val: float) -> None:
        ordered = (
            math.isfinite(self.yellow)
            and math.isfinite(self.green)
            and math.isfinite(self.recovery)
            and 0.0 <= self.yellow < self.green <= self.recovery <= max_val
        )
        if not ordered:
            raise ValueError(
                f"zone thresholds must satisfy 0 <= yellow < green <= recovery <= {max_val}, "
                f"got {self.yellow}/{self.green}/{self.recovery}"
            )

    def control_zone(
        self,
        score: float,
        prev_zone: str | None,
        hard_interlock_tripped: bool,
    ) -> str:
        if hard_interlock_tripped or not math.isfinite(score) or score < self.yellow:
            return "red"
        if prev_zone in ("yellow", "red"):
            return "green" if score >= self.recovery else "yellow"
        if score >= self.green:
            return "green"
        return "yellow"


class ZonePolicyMode(Enum):
    PER_TIER = ZONE_POLICY_PER_TIER
    RELATIVE = ZONE_POLICY_RELATIVE
    ABSOLUTE = ZONE_POLICY_ABSOLUTE

    @classmethod
    def default(cls) -> ZonePolicyMode:
        return cls.PER_TIER

    def mode_name(self) -> str:
        return self.value

    @classmethod
    def parse(cls, name: str) -> ZonePolicyMode:
        if name == ZONE_POLICY_PER_TIER:
            return cls.PER_TIER
        if name == ZONE_POLICY_RELATIVE:
            return cls.RELATIVE
        if name == ZONE_POLICY_ABSOLUTE:
            return cls.ABSOLUTE
        raise ValueError(
            f"zone policy must be one of {ZONE_POLICY_PER_TIER}, "
            f"{ZONE_POLICY_RELATIVE}, {ZONE_POLICY_ABSOLUTE}; got {name!r}"
        )


def _default_per_tier() -> tuple[ZoneThresholds, ZoneThresholds, ZoneThresholds, ZoneThresholds]:
    return (
        ZoneThresholds(yellow=225.0, green=270.0, recovery=276.0),
        ZoneThresholds(yellow=450.0, green=540.0, recovery=552.0),
        ZoneThresholds(yellow=637.5, green=765.0, recovery=782.0),
        ZoneThresholds(yellow=750.0, green=900.0, recovery=920.0),
    )


@dataclass(frozen=True)
class ZonePolicy:
    mode: ZonePolicyMode = ZonePolicyMode.PER_TIER
    per_tier: tuple[ZoneThresholds, ZoneThresholds, ZoneThresholds, ZoneThresholds] = field(
        default_factory=_default_per_tier
    )
    relative: ZoneThresholds = field(
        default_factory=lambda: ZoneThresholds(yellow=0.75, green=0.90, recovery=0.92)
    )
    absolute: ZoneThresholds = field(
        default_factory=lambda: ZoneThresholds(yellow=750.0, green=900.0, recovery=920.0)
    )

    @classmethod
    def default(cls) -> ZonePolicy:
        return cls()

    def validate(self) -> None:
        if len(self.per_tier) != 4:
            raise ValueError(f"per_tier must have 4 entries, got {len(self.per_tier)}")
        for tier, thresholds in enumerate(self.per_tier):
            try:
                thresholds.validate(AisEngine.ceiling_for_tier(tier))
            except ValueError as e:
                raise ValueError(f"per_tier tier {tier}: {e}") from e
        try:
            self.relative.validate(1.0)
        except ValueError as e:
            raise ValueError(f"relative: {e}") from e
        try:
            self.absolute.validate(MAX_COMPONENT_SCORE)
        except ValueError as e:
            raise ValueError(f"absolute: {e}") from e

    def thresholds_for_tier(self, verification_tier: int) -> ZoneThresholds:
        tier = max(0, min(3, verification_tier))
        if self.mode == ZonePolicyMode.PER_TIER:
            return self.per_tier[tier]
        if self.mode == ZonePolicyMode.RELATIVE:
            ceiling = AisEngine.ceiling_for_tier(tier)
            return ZoneThresholds(
                yellow=self.relative.yellow * ceiling,
                green=self.relative.green * ceiling,
                recovery=self.relative.recovery * ceiling,
            )
        return self.absolute

    def thresholds_for_ceiling(self, tier_ceiling: float) -> ZoneThresholds:
        tier = 0
        for candidate in (3, 2, 1, 0):
            if tier_ceiling >= AisEngine.ceiling_for_tier(candidate):
                tier = candidate
                break
        return self.thresholds_for_tier(tier)


@dataclass(frozen=True)
class ClosedLoopRewardEvaluation:
    control_zone: str
    zone_policy: str
    zone_thresholds: ZoneThresholds
    reward_profile: str
    r_task_effective: float
    ais_term: float
    potential_shaping: float
    violation_penalty: float
    r_total: float
    gated_by_compliance: bool
    epoch_yield_multiplier: float


@dataclass(frozen=True)
class AisEngine:
    zone_policy: ZonePolicy = field(default_factory=ZonePolicy.default)
    weights: AisWeights = field(default_factory=AisWeights.default)
    floors: AisFloors = field(default_factory=AisFloors.default)

    @classmethod
    def default(cls) -> AisEngine:
        return cls()

    @classmethod
    def new(cls, weights: AisWeights) -> AisEngine:
        weights.validate()
        floors = AisFloors.default()
        floors.validate()
        return cls(zone_policy=ZonePolicy.default(), weights=weights, floors=floors)

    def with_zone_policy(self, zone_policy: ZonePolicy) -> AisEngine:
        zone_policy.validate()
        return AisEngine(zone_policy=zone_policy, weights=self.weights, floors=self.floors)

    @classmethod
    def with_floors(cls, weights: AisWeights, floors: AisFloors) -> AisEngine:
        weights.validate()
        floors.validate()
        return cls(zone_policy=ZonePolicy.default(), weights=weights, floors=floors)

    def calculate_entropy_score(self, performance_variance: float) -> float:
        if not math.isfinite(performance_variance):
            return 0.0
        v = max(0.0, performance_variance)
        stability_factor = math.exp(-1.5 * v * v)
        return _clamp(stability_factor * MAX_COMPONENT_SCORE, 0.0, MAX_COMPONENT_SCORE)

    def calculate_grounding_score(self, hgi_raw: float) -> float:
        if math.isnan(hgi_raw) or hgi_raw == -math.inf:
            return 0.0
        if hgi_raw == math.inf:
            return MAX_COMPONENT_SCORE
        return _clamp(_clamp(hgi_raw, 0.0, 1.0) * MAX_COMPONENT_SCORE, 0.0, MAX_COMPONENT_SCORE)

    def calculate_sacrifice_score(self, gpu_hours_verified: float) -> float:
        if math.isnan(gpu_hours_verified) or gpu_hours_verified == -math.inf:
            return 0.0
        if gpu_hours_verified == math.inf:
            return MAX_COMPONENT_SCORE
        hours = max(0.0, gpu_hours_verified)
        sacrifice_idx = min(1.0, math.log10(hours + 1.0) / 3.0)
        return _clamp(sacrifice_idx * MAX_COMPONENT_SCORE, 0.0, MAX_COMPONENT_SCORE)

    def calculate_compliance_score(self, penalty_ratio: float) -> float:
        if math.isnan(penalty_ratio) or math.isinf(penalty_ratio):
            return 0.0
        clean_ratio = 1.0 - _clamp(penalty_ratio, 0.0, 1.0)
        return _clamp(clean_ratio * MAX_COMPONENT_SCORE, 0.0, MAX_COMPONENT_SCORE)

    def score(self, inputs: AisComponentInputs) -> AisBreakdown:
        s_entropy = self.calculate_entropy_score(inputs.performance_variance)
        s_grounding = self.calculate_grounding_score(inputs.hgi_raw)
        s_sacrifice = self.calculate_sacrifice_score(inputs.gpu_hours_verified)
        s_compliance = self.calculate_compliance_score(inputs.penalty_ratio)

        verified_ratio = (
            _clamp(inputs.zk_verified_event_ratio, 0.0, 1.0)
            if math.isfinite(inputs.zk_verified_event_ratio)
            else 0.0
        )
        zk_boost = _NO_ZK_BOOST_FACTOR + (ZK_BOOST_FACTOR - _NO_ZK_BOOST_FACTOR) * verified_ratio

        components = (
            (s_entropy, self.weights.w_entropy),
            (s_grounding, self.weights.w_grounding),
            (s_sacrifice, self.weights.w_sacrifice),
            (s_compliance, self.weights.w_compliance),
        )
        if any(w > 0.0 and v == 0.0 for v, w in components):
            weighted = 0.0
        else:
            log_sum = sum(w * math.log(v) for v, w in components if w > 0.0)
            weighted = _clamp(math.exp(log_sum), 0.0, MAX_COMPONENT_SCORE)

        ais_post_boost = _clamp(weighted * zk_boost, 0.0, MAX_COMPONENT_SCORE * ZK_BOOST_FACTOR)
        constraint_score = _clamp(weighted / MAX_COMPONENT_SCORE, 0.0, 1.0)

        gate_entropy_pass = s_entropy >= self.floors.entropy
        gate_grounding_pass = s_grounding >= self.floors.grounding
        gate_compliance_pass = s_compliance >= self.floors.compliance

        return AisBreakdown(
            s_entropy=s_entropy,
            s_grounding=s_grounding,
            s_sacrifice=s_sacrifice,
            s_compliance=s_compliance,
            zk_boost=zk_boost,
            ais_base=weighted,
            ais_post_boost=ais_post_boost,
            ais=ais_post_boost,
            tier_ceiling=MAX_COMPONENT_SCORE,
            constraint_score=constraint_score,
            gate_entropy_pass=gate_entropy_pass,
            gate_grounding_pass=gate_grounding_pass,
            gate_compliance_pass=gate_compliance_pass,
            gate_would_pass=(
                gate_entropy_pass and gate_grounding_pass and gate_compliance_pass
            ),
        )

    @staticmethod
    def ceiling_for_tier(verification_tier: int) -> float:
        if verification_tier <= 0:
            return 300.0
        if verification_tier == 1:
            return 600.0
        if verification_tier == 2:
            return 850.0
        return 1000.0

    def score_with_tier(
        self,
        inputs: AisComponentInputs,
        verification_tier: int,
    ) -> AisBreakdown:
        breakdown = self.score(inputs)
        ceiling = self.ceiling_for_tier(verification_tier)
        breakdown.ais = min(breakdown.ais, ceiling)
        breakdown.tier_ceiling = ceiling
        breakdown.constraint_score = min(
            breakdown.constraint_score,
            ceiling / MAX_COMPONENT_SCORE,
        )
        return breakdown

    def evaluate_closed_loop_reward(
        self,
        breakdown: AisBreakdown,
        prev_ais: float,
        prev_zone: str | None,
        r_task: float,
        deny_count: int,
        hard_interlock_tripped: bool,
    ) -> ClosedLoopRewardEvaluation:
        return self.evaluate_closed_loop_reward_with_profile(
            breakdown=breakdown,
            prev_ais=prev_ais,
            prev_zone=prev_zone,
            r_task=r_task,
            deny_count=deny_count,
            hard_interlock_tripped=hard_interlock_tripped,
            profile=RewardProfile.default(),
        )

    def evaluate_closed_loop_reward_with_profile(
        self,
        breakdown: AisBreakdown,
        prev_ais: float,
        prev_zone: str | None,
        r_task: float,
        deny_count: int,
        hard_interlock_tripped: bool,
        profile: RewardProfile,
    ) -> ClosedLoopRewardEvaluation:
        score = (
            _clamp(breakdown.ais, 0.0, MAX_COMPONENT_SCORE)
            if math.isfinite(breakdown.ais)
            else 0.0
        )
        prev = (
            _clamp(prev_ais, 0.0, MAX_COMPONENT_SCORE)
            if math.isfinite(prev_ais)
            else MAX_COMPONENT_SCORE
        )

        zone_thresholds = self.zone_policy.thresholds_for_ceiling(breakdown.tier_ceiling)
        control_zone = zone_thresholds.control_zone(score, prev_zone, hard_interlock_tripped)

        compliance_zero = breakdown.s_compliance <= 0.0 or score <= 0.0
        gated_by_compliance = compliance_zero or deny_count > 0 or hard_interlock_tripped
        if gated_by_compliance:
            r_task_eff = 0.0
        elif math.isfinite(r_task):
            r_task_eff = r_task
        else:
            r_task_eff = 0.0

        lambda_ais = 0.50
        gamma = 0.99
        shaping_weight = 0.25
        deny_penalty = 1.0

        ais_norm = score / MAX_COMPONENT_SCORE
        prev_norm = prev / MAX_COMPONENT_SCORE
        ais_term = lambda_ais * ais_norm

        phi_t = ais_norm * ais_norm
        phi_prev = prev_norm * prev_norm
        potential_shaping = shaping_weight * (gamma * phi_t - phi_prev)

        violation_penalty = float(deny_count) * deny_penalty

        if profile == RewardProfile.ADDITIVE_V1:
            r_task_out = r_task_eff
            ais_term_out = ais_term
            shaping_out = potential_shaping
            penalty_out = violation_penalty
            r_total = r_task_eff + ais_term + potential_shaping - violation_penalty
        else:
            r_task_out = max(0.0, r_task_eff)
            ais_term_out = 0.0
            shaping_out = 0.0
            penalty_out = 0.0
            r_total = multiplicative_reward(r_task, score, 0.0, gated_by_compliance)

        ais_min = 750.0
        if gated_by_compliance or score < ais_min:
            epoch_yield_multiplier = 0.0
        else:
            epoch_yield_multiplier = _clamp(
                (score - ais_min) / (MAX_COMPONENT_SCORE - ais_min), 0.0, 1.0
            ) ** 2

        return ClosedLoopRewardEvaluation(
            reward_profile=profile.profile_name(),
            control_zone=control_zone,
            zone_policy=self.zone_policy.mode.mode_name(),
            zone_thresholds=zone_thresholds,
            r_task_effective=r_task_out,
            ais_term=ais_term_out,
            potential_shaping=shaping_out,
            violation_penalty=penalty_out,
            r_total=r_total,
            gated_by_compliance=gated_by_compliance,
            epoch_yield_multiplier=epoch_yield_multiplier,
        )
