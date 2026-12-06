"""Anchor-coverage signal evaluation (port of `anchor_coverage.rs`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum


class AnchorCoverageStatus(Enum):
    NO_ACTIVITY = "no_activity"
    CURRENT = "current"
    STALE = "stale"


@dataclass(frozen=True)
class AnchorCoverage:
    status: AnchorCoverageStatus
    events_in_period: int
    last_anchored_at: datetime | None
    last_anchored_epoch: int | None


def apply_stale_penalty(ais: float, coverage: AnchorCoverage, penalty_bps: int) -> float:
    if coverage.status != AnchorCoverageStatus.STALE or penalty_bps == 0:
        return ais
    multiplier = 1.0 - min(penalty_bps, 10_000) / 10_000.0
    return max(0.0, ais * multiplier)


def evaluate(
    events_in_period: int,
    period_start: datetime,
    onchain_anchor_activity: tuple[int, int] | None,
) -> AnchorCoverage:
    last_anchored_at: datetime | None = None
    last_anchored_epoch: int | None = None

    if onchain_anchor_activity is not None:
        epoch, ts = onchain_anchor_activity
        if epoch > 0:
            last_anchored_epoch = epoch
            try:
                last_anchored_at = datetime.fromtimestamp(ts, tz=UTC)
            except (OverflowError, OSError, ValueError):
                last_anchored_at = None

    period_start_secs = int(period_start.timestamp())
    if events_in_period <= 0:
        status = AnchorCoverageStatus.NO_ACTIVITY
    elif last_anchored_at is not None and int(last_anchored_at.timestamp()) >= period_start_secs:
        status = AnchorCoverageStatus.CURRENT
    else:
        status = AnchorCoverageStatus.STALE

    return AnchorCoverage(
        status=status,
        events_in_period=events_in_period,
        last_anchored_at=last_anchored_at,
        last_anchored_epoch=last_anchored_epoch,
    )
