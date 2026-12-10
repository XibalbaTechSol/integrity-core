"""Reconciliation logic for agent anchoring coverage and independent OS witness streams (Shield).

Matches reconciliation.rs.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Sequence

from integrity_oracle.db import ShieldObsRecord

WITNESS_STALENESS_SECS = 15 * 60
DEFAULT_WITNESS_LOOKBACK_SECS = 60 * 60


@dataclass
class WitnessSummary:
    present: bool
    complete: bool
    witnessed: int
    suppressed: int


def witness_query_since(
    reconcile_min: datetime | None,
    now: datetime,
    lookback_secs: int = DEFAULT_WITNESS_LOOKBACK_SECS,
) -> datetime:
    """The reference time from which to query Shield's witness for a coverage window."""
    if reconcile_min is not None:
        return reconcile_min
    return now - timedelta(seconds=lookback_secs)


def evaluate_shield_witness(
    records: Sequence[ShieldObsRecord],
    boundary_ok: bool,
    now: datetime | None = None,
) -> WitnessSummary:
    """Pure evaluation of Shield witness records over a window.

    - Contiguity is per-device across all records in the window.
    - Counts and freshness apply only to is_target rows for this agent.
    - complete requires contiguous interior, boundary_ok, freshness, and presence.
    """
    if now is None:
        now = datetime.now(timezone.utc)

    witnessed = 0
    suppressed = 0
    latest_target: datetime | None = None
    present = False
    per_device: dict[str, list[int]] = defaultdict(list)

    for r in records:
        per_device[r.device_id].append(r.sequence)
        if r.is_target:
            present = True
            witnessed += r.executions_witnessed
            suppressed += r.executions_suppressed
            if latest_target is None or r.window_end > latest_target:
                latest_target = r.window_end

    if not present:
        return WitnessSummary(present=False, complete=False, witnessed=0, suppressed=0)

    # Interior contiguity check per device
    contiguous = True
    for seqs in per_device.values():
        if not seqs:
            continue
        min_seq = min(seqs)
        max_seq = max(seqs)
        if (max_seq - min_seq + 1) != len(seqs):
            contiguous = False
            break

    # Freshness check for target agent
    fresh = False
    if latest_target is not None:
        delta = (now - latest_target).total_seconds()
        fresh = delta <= WITNESS_STALENESS_SECS

    complete = contiguous and boundary_ok and fresh

    return WitnessSummary(
        present=True,
        complete=complete,
        witnessed=witnessed,
        suppressed=suppressed,
    )


def compute_coverage_ratio_and_basis(
    anchored: int,
    observed: int,
    witness: WitnessSummary,
) -> tuple[float | None, str]:
    """Evaluates coverage ratio and basis label."""
    if witness.complete and witness.witnessed > 0:
        return (float(anchored) / float(witness.witnessed), "shield_witness")
    elif observed > 0:
        return (float(anchored) / float(observed), "self_reported")
    else:
        return (None, "self_reported")
