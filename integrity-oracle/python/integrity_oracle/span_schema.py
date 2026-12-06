"""Structural validation for `otel_spans` under `schema_version >= 3` (port of `span_schema.rs`)."""

from __future__ import annotations

import math
from typing import Any

MAX_SPANS_PER_BATCH: int = 500
MAX_TEXT_OUTPUT_BYTES: int = 32_768
MAX_CUSTOM_PROPERTIES: int = 16
MAX_CUSTOM_VALUE_BYTES: int = 4_096

_KNOWN_TOKEN_USAGE_KEYS: tuple[str, ...] = (
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "prompt_tokens_details",
    "completion_tokens_details",
)

_KNOWN_METADATA_KEYS: tuple[str, ...] = (
    "text_output",
    "token_usage",
    "flagged",
    "policy_violation",
    "covered_entity_address",
    "custom",
)

_KNOWN_ENTRY_KEYS: tuple[str, ...] = ("entropy", "grounding", "metadata")


class SchemaViolation(ValueError):
    """Raised when an `otel_spans` batch violates schema_version 3 rules."""


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _check_unit_interval(entry: dict[str, Any], key: str) -> None:
    if key not in entry or entry[key] is None:
        return
    val = entry[key]
    if _is_number(val) and math.isfinite(float(val)) and 0.0 <= float(val) <= 1.0:
        return
    raise SchemaViolation(f"`{key}` must be a number in [0, 1]")


def _check_no_unknown_keys(
    obj: dict[str, Any],
    allowed: tuple[str, ...],
    context: str,
) -> None:
    for key in obj:
        if key not in allowed:
            raise SchemaViolation(
                f"unknown key `{key}` in {context} (schema_version 3 allowlists: {list(allowed)!r})"
            )


def _check_token_usage(usage: Any) -> None:
    if not isinstance(usage, dict):
        raise SchemaViolation("`metadata.token_usage` must be an object")
    _check_no_unknown_keys(usage, _KNOWN_TOKEN_USAGE_KEYS, "metadata.token_usage")
    for key in (
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    ):
        if key in usage:
            v = usage[key]
            if not (_is_number(v) and float(v) >= 0.0):
                raise SchemaViolation(
                    f"`metadata.token_usage.{key}` must be a non-negative number"
                )


def _check_custom(custom: Any) -> None:
    if not isinstance(custom, dict):
        raise SchemaViolation("`metadata.custom` must be an object")
    if len(custom) > MAX_CUSTOM_PROPERTIES:
        raise SchemaViolation(
            f"`metadata.custom` has {len(custom)} properties, exceeds max {MAX_CUSTOM_PROPERTIES}"
        )
    for key, value in custom.items():
        if isinstance(value, str):
            within_bounds = len(value.encode("utf-8")) <= MAX_CUSTOM_VALUE_BYTES
        elif isinstance(value, bool) or _is_number(value):
            within_bounds = True
        else:
            within_bounds = False
        if not within_bounds:
            raise SchemaViolation(
                f"`metadata.custom.{key}` must be a string (<= {MAX_CUSTOM_VALUE_BYTES} bytes), "
                "number, or boolean"
            )


def _check_metadata(metadata: Any) -> None:
    if not isinstance(metadata, dict):
        raise SchemaViolation("`metadata` must be an object")
    _check_no_unknown_keys(metadata, _KNOWN_METADATA_KEYS, "metadata")

    if "text_output" in metadata:
        text = metadata["text_output"]
        if not isinstance(text, str):
            raise SchemaViolation("`metadata.text_output` must be a string")
        if len(text.encode("utf-8")) > MAX_TEXT_OUTPUT_BYTES:
            raise SchemaViolation(
                f"`metadata.text_output` exceeds {MAX_TEXT_OUTPUT_BYTES} bytes"
            )

    if "token_usage" in metadata:
        _check_token_usage(metadata["token_usage"])

    for key in ("flagged", "policy_violation"):
        if key in metadata and not isinstance(metadata[key], bool):
            raise SchemaViolation(f"`metadata.{key}` must be a boolean")

    if "covered_entity_address" in metadata:
        addr = metadata["covered_entity_address"]
        if not (
            isinstance(addr, str)
            and len(addr) == 42
            and addr.startswith("0x")
            and all(c in "0123456789abcdefABCDEF" for c in addr[2:])
        ):
            raise SchemaViolation(
                "`metadata.covered_entity_address` must be a 0x-prefixed 20-byte hex address"
            )

    if "custom" in metadata:
        _check_custom(metadata["custom"])


def _check_entry(entry: Any) -> None:
    if not isinstance(entry, dict):
        raise SchemaViolation("each otel_spans entry must be an object")
    _check_no_unknown_keys(entry, _KNOWN_ENTRY_KEYS, "otel_spans entry")
    _check_unit_interval(entry, "entropy")
    _check_unit_interval(entry, "grounding")
    if "metadata" in entry:
        _check_metadata(entry["metadata"])


def validate_batch(batch: list[Any]) -> None:
    """Validate an entire `otel_spans` batch against the schema_version 3 allowlist."""
    if len(batch) > MAX_SPANS_PER_BATCH:
        raise SchemaViolation(
            f"otel_spans has {len(batch)} entries, exceeds max {MAX_SPANS_PER_BATCH}"
        )
    for entry in batch:
        _check_entry(entry)
