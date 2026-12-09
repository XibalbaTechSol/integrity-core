"""Reconciliation logic for anchoring coverage and Shield witness streams (port of `reconciliation.rs`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

WITNESS_STALENESS_SECS: int = 15 * 60
DEFAULT_WITNESS_LOOKBACK_SECS: int = 60 * 60


@dataclass(frozen=True)
class WitnessSummary:
    present: bool
    complete: bool
    witnessed: int
    suppressed: int


@dataclass(frozen=True)
class ShieldObsRecord:
    device_id: str
    sequence: int
    executions_witnessed: int
    executions_suppressed: int
    window_end: datetime
    is_target: bool


def witness_query_since(
    reconcile_min: datetime | None,
    now: datetime,
    lookback_secs: int = DEFAULT_WITNESS_LOOKBACK_SECS,
) -> datetime:
    if reconcile_min is not None:
        return reconcile_min
    return now - timedelta(seconds=lookback_secs)


def evaluate_shield_witness(
    records: list[ShieldObsRecord],
    boundary_ok: bool,
    now: datetime,
) -> WitnessSummary:
    witnessed = 0
    suppressed = 0
    latest_target: datetime | None = None
    present = False
    per_device: dict[str, list[int]] = {}

    for r in records:
        per_device.setdefault(r.device_id, []).append(r.sequence)
        if r.is_target:
            present = True
            witnessed += r.executions_witnessed
            suppressed += r.executions_suppressed
            if latest_target is None or r.window_end > latest_target:
                latest_target = r.window_end

    if not present:
        return WitnessSummary(present=False, complete=False, witnessed=0, suppressed=0)

    contiguous = all(
        (max(seqs) - min(seqs) + 1) == len(seqs) for seqs in per_device.values() if seqs
    )
    fresh = (
        latest_target is not None
        and int((now - latest_target).total_seconds()) <= WITNESS_STALENESS_SECS
    )

    return WitnessSummary(
        present=True,
        complete=contiguous and boundary_ok and fresh,
        witnessed=witnessed,
        suppressed=suppressed,
    )


def compute_coverage_ratio_and_basis(
    anchored: int,
    observed: int,
    witness: WitnessSummary,
) -> tuple[float | None, str]:
    if witness.complete and witness.witnessed > 0:
        return float(anchored) / float(witness.witnessed), "shield_witness"
    if observed > 0:
        return float(anchored) / float(observed), "self_reported"
    return None, "self_reported"
