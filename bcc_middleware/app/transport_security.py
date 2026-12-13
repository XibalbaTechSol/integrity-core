"""Secure-transport policy for outbound network calls.

Deliberately duplicated per package (packages do not import each other);
keep the copies in sync with integrity-sdk/integrity_sdk/transport_security.py.

One rule, applied everywhere a base URL enters the SDK:

* ``https`` (or ``wss``) is always fine.
* Plaintext ``http`` is fine only to a host that cannot be reached from the
  public internet: loopback, RFC-1918 / link-local / unique-local addresses,
  single-label names (docker-compose service names such as ``oracle-backend``),
  and reserved internal suffixes (``.local``, ``.internal``, ``.test``,
  ``.invalid``, ``.localhost``).
* Plaintext to a public host is refused -- signed payloads keep integrity but
  not confidentiality, and a bearer token sent that way is simply published.
  The explicit escape hatch is ``INTEGRITY_ALLOW_INSECURE_HTTP=1`` for a
  deliberate, understood exception (never set it where a bearer token flies).
* Credentials never ride in the URL: userinfo and sensitive query parameters
  (``token``, ``api_key``, ...) are refused, because URLs end up in logs,
  proxies, and error messages. Send secrets in the ``Authorization`` header.
  (RPC provider keys in the *path*, e.g. Alchemy, are the provider's own
  design; those URLs must be passed through :func:`redact_url` before logging.)

TLS verification is never disabled anywhere in this package: ``requests`` /
``httpx`` / ``urllib`` defaults verify certificates, and no call site passes
``verify=False``. This module is the guard that keeps plaintext from making
that moot.
"""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import parse_qsl, urlparse

_INTERNAL_SUFFIXES = (".local", ".internal", ".test", ".invalid", ".localhost", ".home.arpa")
_SENSITIVE_QUERY_KEYS = {
    "token", "access_token", "auth_token", "api_key", "apikey", "api-key",
    "secret", "password", "passwd", "auth", "authorization", "key",
    "private_key", "session", "cookie",
}
_PRODUCTION_VALUES = {"production", "prod", "staging", "stage"}


class InsecureTransportError(ValueError):
    """A configured endpoint would send data (or a credential) in plaintext."""


def is_production_env(env: dict | None = None) -> bool:
    """True when INTEGRITY_ENV / ENVIRONMENT / APP_ENV names a real deployment."""
    source = os.environ if env is None else env
    for name in ("INTEGRITY_ENV", "ENVIRONMENT", "APP_ENV"):
        if (source.get(name) or "").strip().lower() in _PRODUCTION_VALUES:
            return True
    return False


def _allow_insecure_http(env: dict | None = None) -> bool:
    source = os.environ if env is None else env
    return (source.get("INTEGRITY_ALLOW_INSECURE_HTTP") or "").strip().lower() in ("1", "true", "yes")


def host_is_internal(host: str | None) -> bool:
    """Loopback / private / link-local / single-label / reserved-suffix hosts."""
    if not host:
        return False
    host = host.strip().strip("[]").lower().rstrip(".")
    if host in ("localhost",) or host.endswith(_INTERNAL_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # A single label can only resolve via search domains / compose DNS,
        # never as a public FQDN.
        return "." not in host
    return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified


def validate_endpoint_url(
    url: str,
    *,
    name: str = "endpoint URL",
    bearer_credential: bool = False,
    allow_sensitive_query: bool = False,
    env: dict | None = None,
) -> str:
    """Return ``url`` unchanged, or raise :class:`InsecureTransportError`.

    ``bearer_credential=True`` marks a call that will send an Authorization
    header: plaintext to a public host is then refused even if the
    INTEGRITY_ALLOW_INSECURE_HTTP escape hatch is set.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https", "ws", "wss"):
        raise InsecureTransportError(f"{name} must be an http(s) URL, got scheme {parsed.scheme!r}")
    if not parsed.hostname:
        raise InsecureTransportError(f"{name} has no host: {redact_url(url)}")
    if parsed.username or parsed.password:
        raise InsecureTransportError(
            f"{name} must not embed credentials in the URL userinfo; use an Authorization header"
        )
    if not allow_sensitive_query:
        bad = [k for k, _ in parse_qsl(parsed.query) if k.lower() in _SENSITIVE_QUERY_KEYS]
        if bad:
            raise InsecureTransportError(
                f"{name} must not carry {bad[0]!r} in the query string (URLs are logged); "
                "use an Authorization header"
            )
    if parsed.scheme in ("http", "ws") and not host_is_internal(parsed.hostname):
        if bearer_credential or not _allow_insecure_http(env):
            raise InsecureTransportError(
                f"refusing plaintext {parsed.scheme}:// to public host {parsed.hostname} for {name}; "
                "use https:// (loopback/private/compose hosts may stay http://)"
            )
    return url


def redact_url(url: str) -> str:
    """A log-safe rendering: scheme + host + port only.

    Drops userinfo, path, and query -- RPC provider API keys live in the path
    and database passwords in the userinfo, so neither may reach a log line.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return "<unparseable-url>"
    if not parsed.hostname:
        return "<url-without-host>"
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{host}{port}/<redacted>"


def validate_database_url(url: str, *, name: str = "DATABASE_URL") -> str:
    """Postgres to a public host must require TLS (sslmode=require or stricter).

    ``sslmode=prefer``/``allow`` silently fall back to plaintext, so they do
    not count. Loopback/private/compose hosts may stay plaintext.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise InsecureTransportError(f"{name} must be a postgres:// URL")
    if parsed.hostname and not host_is_internal(parsed.hostname):
        sslmode = dict(parse_qsl(parsed.query)).get("sslmode", "").lower()
        if sslmode not in ("require", "verify-ca", "verify-full"):
            raise InsecureTransportError(
                f"{name} points at public host {parsed.hostname} without TLS; "
                "append ?sslmode=verify-full (or at minimum sslmode=require)"
            )
    return url


def validate_redis_url(url: str, *, name: str = "REDIS_URL") -> str:
    """Redis to a public host must be rediss:// (TLS); internal may be redis://."""
    parsed = urlparse(url)
    if parsed.scheme not in ("redis", "rediss"):
        raise InsecureTransportError(f"{name} must be a redis:// or rediss:// URL")
    if parsed.scheme == "redis" and parsed.hostname and not host_is_internal(parsed.hostname):
        raise InsecureTransportError(
            f"{name} points at public host {parsed.hostname} over plaintext redis://; use rediss://"
        )
    return url


def parse_cors_origins(raw: str | None, *, env: dict | None = None) -> list[str]:
    """CORS_ALLOWED_ORIGINS: comma-separated origins, or ``*`` outside production.

    Unset means ``*`` in local dev (dashboard convenience) and *no* browser
    origins in production -- a public API must not reflect every origin, and
    ``*`` combined with credentials is refused outright in production.
    """
    if raw is None or not raw.strip():
        return [] if is_production_env(env) else ["*"]
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    if "*" in origins and is_production_env(env):
        raise InsecureTransportError(
            "CORS_ALLOWED_ORIGINS=* is refused in production; list the dashboard origin(s) explicitly"
        )
    for origin in origins:
        if origin != "*":
            validate_endpoint_url(origin, name="CORS origin")
    return origins
