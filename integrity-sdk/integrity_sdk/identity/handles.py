"""One canonical form for XNS handles.

The verified defect this module removes: the on-chain name service keys a handle
as `keccak256(bytes(handle))` (case-sensitive) while the Oracle directory is
unique on `lower(handle)`. So `integrity.agy` and `Integrity.AGY` are two
different names on chain and the same name in the directory. Any identity system
that resolves names has to pick one normalisation and apply it everywhere, or
two different agents can end up sharing one lookup.

Rule: NFKC normalisation, then casefold, then a charset check. NFKC before
casefold because casefolding a compatibility character can produce a different
result than the other order for some scripts, and the result must be stable for
anyone who applies the rule independently.

A handle is a display alias. It is never an authorization input, never a scope
key, and never proof of anything. It resolves to a subject identifier; the
subject identifier is what carries authority.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Final

HANDLE_MIN_CHARS: Final = 3
HANDLE_MAX_CHARS: Final = 32

# Letters, digits, dot, hyphen, underscore. No leading hyphen/underscore, no
# trailing separator, no consecutive dots: the three shapes people mistype.
_HANDLE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?$")
_RESERVED: Final = frozenset(
    {
        "admin",
        "administrator",
        "integrity",
        "oracle",
        "root",
        "support",
        "system",
        "xibalba",
        "xns",
    }
)


class HandleError(ValueError):
    """A handle is malformed, reserved, or ambiguous after normalisation."""


def canonical_handle(handle: str) -> str:
    """Return the single canonical form of `handle`.

    Raises HandleError when the result is not a legal handle. Callers must
    persist and compare only the canonical form; storing the raw input is how
    the two-namespace disagreement happened.
    """
    if not isinstance(handle, str):
        raise HandleError("handle must be a string")
    normalised = unicodedata.normalize("NFKC", handle).strip().casefold()
    if normalised.startswith("@"):
        normalised = normalised[1:]
    if not (HANDLE_MIN_CHARS <= len(normalised) <= HANDLE_MAX_CHARS):
        raise HandleError(
            f"handle must be {HANDLE_MIN_CHARS}-{HANDLE_MAX_CHARS} characters after "
            f"normalisation, got {len(normalised)}"
        )
    if not _HANDLE_RE.match(normalised):
        raise HandleError(
            "handle must contain only lowercase letters, digits, '.', '-', '_' and must "
            "start and end with a letter or digit"
        )
    if "." in normalised and ".." in normalised:
        raise HandleError("handle must not contain consecutive dots")
    if normalised in _RESERVED:
        raise HandleError(f"handle {normalised!r} is reserved")
    return normalised


def handle_key(handle: str) -> bytes:
    """The exact bytes an on-chain name service must hash.

    Returns the UTF-8 bytes of the canonical form, so the on-chain key and the
    directory key are over the same preimage.
    """
    return canonical_handle(handle).encode("utf-8")


def handles_equivalent(left: str, right: str) -> bool:
    """True when two handle spellings canonicalise to the same handle."""
    try:
        return canonical_handle(left) == canonical_handle(right)
    except HandleError:
        return False
