"""Route-surface parity between the canonical Rust oracle and this Python oracle.

The Rust oracle (``backend/src/routes.rs``) is canonical and deployed; the Python
oracle must expose the same routes. This test parses the Rust route table and
asserts every Rust route exists in the FastAPI app, except the explicitly listed
known-missing set. Adding a Rust route without a Python counterpart (or removing
a Python alias) fails here instead of silently 404ing in one deployment.

Python-only extras (``/api/v1/*`` aliases, ``/``, ``/health``, ...) are a
documented superset, not asserted away: see
``audits/parts/oracle-parity.md`` in the workspace.
"""
from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock

from integrity_oracle.app import create_app
from integrity_oracle.ratelimit import RateLimiter
from integrity_oracle.state import AppState
from integrity_oracle.stream import EventBroadcaster
from integrity_oracle.subjects import InMemorySubjectStore

# Rust routes with no Python handler yet. Each needs a real implementation, not
# an alias: the Python domain modules do not yet cover these behaviors.
# Keep this list exact — implementing one must remove it here.
KNOWN_MISSING = {
    ("POST", "/v1/agent/{}/verify/github"),  # GitHub repo ownership fetch + verify
    ("POST", "/v1/agent/{}/verify/tee/challenge"),  # Nitro attestation challenge
    ("POST", "/v1/agent/{}/verify/tee"),  # Nitro attestation verification wiring
    ("POST", "/v1/agent/{}/verify/kyc/challenge"),  # provider-keyed KYC challenge
    ("POST", "/v1/agent/{}/verify/{}/revoke/challenge"),  # verification revocation
    ("POST", "/v1/agent/{}/verify/{}/revoke"),  # verification revocation
    ("POST", "/v1/audit/anchor"),  # anchor-event ingest (API-key gated in Rust)
}


def _normalize(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def _rust_routes() -> set[tuple[str, str]]:
    routes_rs = (
        Path(__file__).resolve().parents[2] / "backend" / "src" / "routes.rs"
    )
    text = routes_rs.read_text()
    routes: set[tuple[str, str]] = set()
    for match in re.finditer(r'\.route\(\s*"([^"]+)"\s*,\s*(get|post)\(', text):
        routes.add((match.group(2).upper(), _normalize(match.group(1))))
    # Chained `.get(...).post(...)` on one path (erc8004, memory/anchor).
    for match in re.finditer(
        r'\.route\(\s*"([^"]+)"\s*,\s*get\([^)]*\)\.post\(', text
    ):
        routes.add(("POST", _normalize(match.group(1))))
    return routes


def _python_routes() -> set[tuple[str, str]]:
    config = MagicMock()
    state = AppState(
        pool=MagicMock(),
        rate_limiter=RateLimiter(),
        config=config,
        broadcaster=EventBroadcaster(),
        subject_store=InMemorySubjectStore(),
    )
    app = create_app(state)
    # OpenAPI paths, not app.routes: newer FastAPI wraps included routers lazily,
    # so app.routes no longer enumerates every endpoint.
    routes: set[tuple[str, str]] = set()
    for path, operations in app.openapi()["paths"].items():
        for method in operations:
            if method.upper() in {"GET", "POST", "PUT", "DELETE", "PATCH"}:
                routes.add((method.upper(), _normalize(path)))
    routes.add(("GET", "/healthz"))
    routes.add(("GET", "/health"))
    routes.add(("GET", "/"))
    return routes


def test_python_exposes_every_rust_route_except_known_missing():
    rust = _rust_routes()
    assert len(rust) >= 60, f"route table parse looks broken: {sorted(rust)}"
    missing = rust - _python_routes()
    assert missing == KNOWN_MISSING, (
        f"route parity drift: missing={sorted(missing)} "
        f"known_missing={sorted(KNOWN_MISSING)}"
    )


def test_subject_routes_exist_in_both_oracles():
    expected = {
        ("POST", "/v1/subject/challenge"),
        ("POST", "/v1/subject/register"),
        ("GET", "/v1/subject/{}"),
        ("POST", "/v1/subject/{}/rotate"),
    }
    assert expected <= _rust_routes()
    assert expected <= _python_routes()
