"""Secure transport: the CLI never sends its bearer token over plaintext."""

import pytest

from integrity_cli import config
from integrity_cli.client import IntegrityClient
from integrity_cli.transport_security import InsecureTransportError, redact_url


def test_client_refuses_plaintext_public_base_url():
    with pytest.raises(InsecureTransportError):
        IntegrityClient(base_url="http://oracle.example.com")


def test_bearer_token_refused_over_plaintext_public(monkeypatch):
    # Construction without a token is the non-credential case; once a token is
    # configured the request path must refuse plaintext to a public host.
    monkeypatch.setenv("INTEGRITY_ALLOW_INSECURE_HTTP", "1")
    client = IntegrityClient(base_url="http://oracle.example.com")
    config.set_config_value("AUTH_TOKEN", "real-token-value")
    config.set_config_value("ENVIRONMENT", "local")
    with pytest.raises(InsecureTransportError):
        client.get("/v1/agents")


def test_localhost_and_https_allowed():
    IntegrityClient(base_url="http://localhost:8080")
    IntegrityClient(base_url="https://integrity-oracle-7klo.onrender.com")


def test_redact_rpc_url_with_provider_key():
    assert redact_url("https://base.example.com/v2/SECRET") == "https://base.example.com/<redacted>"
