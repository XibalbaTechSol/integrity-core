"""Server-side re-derivation of AIS input signals from signed `otel_spans` (port of `derive.rs`)."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from typing import Any

UNGROUNDED_MARKERS: tuple[str, ...] = (
    "hallucinate",
    "not sure",
    "i don't know",
    "i'm not certain",
)

TOKENS_PER_GPU_HOUR_PROXY: float = 50_000.0


def lexical_stability_score(text: str) -> float:
    """Normalized inverted Shannon entropy over word frequencies in `[0, 1]`."""
    words = text.split()
    if len(words) <= 1:
        return 1.0
    counts = Counter(words)
    total = float(len(words))
    shannon_entropy = sum(-(c / total) * math.log2(c / total) for c in counts.values())
    max_entropy = math.log2(len(counts)) if len(counts) > 1 else 1.0
    normalized_entropy = shannon_entropy / max_entropy if max_entropy > 0.0 else 0.0
    return 1.0 - max(0.0, min(1.0, normalized_entropy))


def keyword_grounding_score(text: str) -> float:
    lowered = text.lower()
    if any(marker in lowered for marker in UNGROUNDED_MARKERS):
        return 0.40
    return 0.95


def _entry_text_output(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    meta = entry.get("metadata")
    if not isinstance(meta, dict):
        return None
    text = meta.get("text_output")
    return text if isinstance(text, str) else None


def _entry_entropy(entry: Any) -> float | None:
    text = _entry_text_output(entry)
    return lexical_stability_score(text) if text is not None else None


def _entry_grounding(entry: Any) -> float | None:
    text = _entry_text_output(entry)
    return keyword_grounding_score(text) if text is not None else None


def derive_entropy(batch: list[Any]) -> float:
    values = [v for e in batch if (v := _entry_entropy(e)) is not None]
    if not values:
        return 0.0
    return sum(values) / len(values)


def derive_grounding(batch: list[Any]) -> float:
    values = [v for e in batch if (v := _entry_grounding(e)) is not None]
    if not values:
        return 0.0
    return sum(values) / len(values)


def _positive_int(source: dict[str, Any] | None, key: str) -> int:
    if not isinstance(source, dict):
        return 0
    val = source.get(key)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    if isinstance(val, float) and not math.isfinite(val):
        return 0
    n = int(val)
    return max(0, n)


def entry_token_total(entry: Any) -> int:
    """Total tokens processed for one telemetry entry.

    Pinned across `integrity-oracle` and `integrity-sdk` by `spec/token-accounting/vectors.json`.
    """
    if not isinstance(entry, dict):
        return 0
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return 0
    usage = metadata.get("token_usage")
    usage_dict = usage if isinstance(usage, dict) else None

    total = _positive_int(usage_dict, "total_tokens")
    if total == 0:
        total = (
            _positive_int(usage_dict, "prompt_tokens")
            + _positive_int(usage_dict, "completion_tokens")
            + _positive_int(usage_dict, "input_tokens")
            + _positive_int(usage_dict, "output_tokens")
        )

    total += (
        _positive_int(usage_dict, "cache_creation_input_tokens")
        + _positive_int(usage_dict, "cache_read_input_tokens")
        + _positive_int(usage_dict, "cache_creation_tokens")
        + _positive_int(usage_dict, "cache_read_tokens")
    )

    if total == 0:
        total = _positive_int(metadata, "input_tokens") + _positive_int(metadata, "output_tokens")

    return total


def derive_sacrifice(batch: list[Any]) -> float:
    total_tokens = sum(entry_token_total(e) for e in batch)
    if total_tokens <= 0:
        return 0.0
    return float(total_tokens) / TOKENS_PER_GPU_HOUR_PROXY


def _entry_flagged(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return False

    def _truthy(key: str) -> bool:
        if key not in metadata:
            return False
        v = metadata[key]
        if isinstance(v, bool):
            return v
        return v is not None

    return _truthy("policy_violation") or _truthy("flagged")


def self_reported_compliance(batch: list[Any]) -> float:
    if not batch:
        return 0.0
    flagged_count = sum(1 for e in batch if _entry_flagged(e))
    return 1.0 - (flagged_count / len(batch))


def entry_covered_entity_address(batch: list[Any]) -> str | None:
    for entry in batch:
        if isinstance(entry, dict):
            meta = entry.get("metadata")
            if isinstance(meta, dict):
                addr = meta.get("covered_entity_address")
                if isinstance(addr, str):
                    return addr
    return None


@dataclass(frozen=True)
class RecomputedSignals:
    entropy: float
    grounding: float
    sacrifice: float
    sacrifice_proxy: float
    sacrifice_observed: bool


def recompute(batch: list[Any]) -> RecomputedSignals:
    return RecomputedSignals(
        entropy=derive_entropy(batch),
        grounding=derive_grounding(batch),
        sacrifice=0.0,
        sacrifice_proxy=derive_sacrifice(batch),
        sacrifice_observed=False,
    )


def zero_axis_reasons(batch: list[Any]) -> list[tuple[str, str]]:
    axes: list[tuple[str, str]] = []
    if not any(_entry_entropy(e) is not None for e in batch):
        axes.append(("entropy", "no scoreable text evidence"))
    if not any(_entry_grounding(e) is not None for e in batch):
        axes.append(("grounding", "no scoreable text evidence"))
    if sum(entry_token_total(e) for e in batch) <= 0:
        axes.append(("sacrifice", "no positive token usage evidence"))
    if not batch:
        axes.append(("compliance", "empty telemetry batch"))
    return axes
