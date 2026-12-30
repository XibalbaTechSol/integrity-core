"""Secure transport: Settings refuses plaintext public endpoints / prod CORS *."""

import pytest

from app.config import Settings
from app.transport_security import InsecureTransportError


@pytest.mark.parametrize("kwargs", [
    {"opa_url": "http://opa.example.com:8181"},
    {"oracle_url": "http://oracle.example.com:8080"},
    {"rpc_url": "http://rpc.example.com:8545"},
    {"pack_opa_url": "http://opa.example.com:8181"},
])
def test_settings_refuses_plaintext_public_endpoints(kwargs):
    with pytest.raises(InsecureTransportError):
        Settings(**kwargs)


def test_settings_allows_internal_and_https():
    Settings(opa_url="http://opa:8181", oracle_url="http://oracle-backend:8080",
             rpc_url="https://sepolia.base.org")
    Settings(oracle_url="https://integrity-oracle-7klo.onrender.com")


def test_cors_wildcard_refused_in_production(monkeypatch):
    monkeypatch.setenv("INTEGRITY_ENV", "production")
    with pytest.raises(ValueError):
        Settings(cors_allowed_origins="*")
    Settings(cors_allowed_origins="https://dash.example.com")
