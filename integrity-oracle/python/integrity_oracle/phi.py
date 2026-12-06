"""Defense-in-depth PHI/PII/secret backstop for telemetry ingestion (port of `phi.rs`)."""

from __future__ import annotations

import re
from typing import Any

from integrity_oracle.config import PhiBackstopMode

_PHI_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    ("API_KEY", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("API_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("API_KEY", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{20,}=*", re.IGNORECASE)),
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("CREDIT_CARD", re.compile(r"\b(?:\d[ -]*?){13,16}\b")),
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    (
        "PHONE",
        re.compile(r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b"),
    ),
    (
        "MRN",
        re.compile(
            r"\b(?:MRN|Medical Record (?:Number|No\.?))[:\s#]*[A-Za-z0-9-]{4,}\b",
            re.IGNORECASE,
        ),
    ),
]


def scan_text(text: str) -> list[str]:
    """Scan a string for raw PHI/PII/secret patterns; returns matched categories."""
    return [cat for cat, pattern in _PHI_PATTERNS if pattern.search(text)]


def scan_json_value(value: Any, found: list[str]) -> None:
    """Recursively scan JSON string leaves only (numbers, bools, and None skipped)."""
    if isinstance(value, str):
        found.extend(scan_text(value))
    elif isinstance(value, list):
        for item in value:
            scan_json_value(item, found)
    elif isinstance(value, dict):
        for v in value.values():
            scan_json_value(v, found)


class PhiBackstopRejected(ValueError):
    def __init__(self, categories: list[str]) -> None:
        self.categories = categories
        super().__init__(f"PHI backstop rejected categories: {categories}")


def apply_backstop(mode: PhiBackstopMode, hits: list[str]) -> list[str] | None:
    """Apply configured backstop policy to scan hits.

    - Returns `None` when clean or `mode == OFF`.
    - Returns sorted, deduplicated categories when `mode == FLAG`.
    - Raises `PhiBackstopRejected(categories)` when `mode == REJECT`.
    """
    if mode == PhiBackstopMode.OFF or not hits:
        return None
    categories = sorted(set(hits))
    if mode == PhiBackstopMode.REJECT:
        raise PhiBackstopRejected(categories)
    return categories
