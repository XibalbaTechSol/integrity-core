"""Secure transport: plaintext only to internal hosts, no credentials in URLs."""

import pytest

from integrity_sdk.transport_security import (
    InsecureTransportError,
    host_is_internal,
    parse_cors_origins,
    redact_url,
    validate_database_url,
    validate_endpoint_url,
    validate_redis_url,
)


@pytest.mark.parametrize("url", [
    "http://localhost:8080",
    "http://127.0.0.1:8545",
    "http://oracle-backend:8080",          # compose service name
    "http://host.docker.internal:8545",
    "http://10.0.0.5:8181",
    "http://192.168.1.10:8000",
    "http://[::1]:4317",
    "https://oracle.example.com",
])
def test_allowed_endpoints(url):
    assert validate_endpoint_url(url, name="oracle_url") == url


@pytest.mark.parametrize("url", [
    "http://oracle.example.com:8080",
    "http://8.8.8.8:8080",
    "ws://oracle.example.com/stream",
])
def test_plaintext_public_host_refused(url, monkeypatch):
    monkeypatch.delenv("INTEGRITY_ALLOW_INSECURE_HTTP", raising=False)
    with pytest.raises(InsecureTransportError):
        validate_endpoint_url(url, name="oracle_url")


def test_bearer_refused_even_with_escape_hatch(monkeypatch):
    monkeypatch.setenv("INTEGRITY_ALLOW_INSECURE_HTTP", "1")
    # Escape hatch covers a deliberate non-credential exception...
    assert validate_endpoint_url("http://oracle.example.com", name="x")
    # ...but never a bearer token.
    with pytest.raises(InsecureTransportError):
        validate_endpoint_url("http://oracle.example.com", name="x", bearer_credential=True)


@pytest.mark.parametrize("url", [
    "https://user:pass@oracle.example.com",
    "https://oracle.example.com/?token=abc",
    "https://oracle.example.com/?api_key=abc",
    "ftp://oracle.example.com",
])
def test_credentials_in_url_refused(url):
    with pytest.raises(InsecureTransportError):
        validate_endpoint_url(url, name="oracle_url")


def test_rpc_query_key_allowed_only_when_opted_in():
    url = "https://rpc.example.com/?api_key=abc"
    assert validate_endpoint_url(url, name="RPC_URL", allow_sensitive_query=True) == url


def test_database_and_redis_tls():
    with pytest.raises(InsecureTransportError):
        validate_database_url("postgres://u:p@db.example.com:5432/x")
    with pytest.raises(InsecureTransportError):
        validate_database_url("postgres://u:p@db.example.com:5432/x?sslmode=prefer")
    assert validate_database_url("postgres://u:p@db.example.com:5432/x?sslmode=verify-full")
    assert validate_database_url("postgres://u:p@postgres:5432/x")
    with pytest.raises(InsecureTransportError):
        validate_redis_url("redis://cache.example.com:6379")
    assert validate_redis_url("rediss://cache.example.com:6379")
    assert validate_redis_url("redis://redis:6379")


def test_cors_origins_production_rules():
    assert parse_cors_origins(None, env={}) == ["*"]
    assert parse_cors_origins(None, env={"INTEGRITY_ENV": "production"}) == []
    with pytest.raises(InsecureTransportError):
        parse_cors_origins("*", env={"INTEGRITY_ENV": "production"})
    assert parse_cors_origins(
        "https://dash.example.com, http://localhost:5173",
        env={"INTEGRITY_ENV": "production"},
    ) == ["https://dash.example.com", "http://localhost:5173"]


def test_redact_url_drops_secrets():
    assert redact_url("https://rpc.example.com/v2/SECRET?x=1") == "https://rpc.example.com/<redacted>"
    assert redact_url("postgres://u:p@db.example.com:5432/x") == "postgres://db.example.com:5432/<redacted>"


def test_host_classification():
    assert host_is_internal("localhost")
    assert host_is_internal("bcc-middleware")
    assert not host_is_internal("oracle.example.com")
    assert not host_is_internal("8.8.8.8")


def test_client_refuses_plaintext_public_oracle():
    from integrity_sdk.client import IntegrityClient

    with pytest.raises(InsecureTransportError):
        IntegrityClient("agent-a", oracle_url="http://oracle.example.com", auto_flush=False,
                        enable_otel_export=False)


def test_cortex_transport_refuses_bearer_over_plaintext():
    from integrity_sdk.integrations.cortex import CortexTransport

    with pytest.raises(InsecureTransportError):
        CortexTransport("http://cortex.example.com", "bearer-secret")
    # Internal/compose host stays allowed (local stack).
    CortexTransport("http://cortex", "bearer-secret")


def test_otlp_exporter_refuses_plaintext_public():
    from integrity_sdk.telemetry import core

    core._initialized = False
    try:
        with pytest.raises(ValueError):
            core.init_telemetry("agent-a", endpoint="collector.example.com:4317", insecure=True)
    finally:
        core._initialized = False
