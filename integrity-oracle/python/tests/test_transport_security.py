"""Secure transport: config validation, CORS, shield-token auth, OTLP bind."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from integrity_oracle.config import Config
from integrity_oracle.transport_security import InsecureTransportError


def _env(monkeypatch, **overrides):
    base = {
        "DATABASE_URL": "postgres://u:p@postgres:5432/integrity",
        "RPC_URL": "http://localhost:8545",
    }
    base.update(overrides)
    for key in ("REDIS_URL", "CORS_ALLOWED_ORIGINS", "INTEGRITY_ENV", "ENVIRONMENT", "APP_ENV", "ORACLE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    for key, value in base.items():
        monkeypatch.setenv(key, value)


def test_config_refuses_plaintext_public_rpc(monkeypatch):
    _env(monkeypatch, RPC_URL="http://rpc.example.com:8545")
    with pytest.raises(InsecureTransportError):
        Config.from_env()


def test_config_refuses_public_db_without_sslmode(monkeypatch):
    _env(monkeypatch, DATABASE_URL="postgres://u:p@db.example.com:5432/x")
    with pytest.raises(InsecureTransportError):
        Config.from_env()
    _env(monkeypatch, DATABASE_URL="postgres://u:p@db.example.com:5432/x?sslmode=verify-full")
    Config.from_env()


def test_config_refuses_plaintext_public_redis(monkeypatch):
    _env(monkeypatch, REDIS_URL="redis://cache.example.com:6379")
    with pytest.raises(InsecureTransportError):
        Config.from_env()


def test_config_cors_production(monkeypatch):
    _env(monkeypatch, INTEGRITY_ENV="production", ORACLE_API_KEY="internal-key")
    assert Config.from_env().cors_allowed_origins == []
    _env(monkeypatch, INTEGRITY_ENV="production", ORACLE_API_KEY="k", CORS_ALLOWED_ORIGINS="*")
    with pytest.raises(InsecureTransportError):
        Config.from_env()
    _env(monkeypatch, INTEGRITY_ENV="production", ORACLE_API_KEY="k",
         CORS_ALLOWED_ORIGINS="https://dash.example.com")
    assert Config.from_env().cors_allowed_origins == ["https://dash.example.com"]


def test_config_repr_hides_credentials(monkeypatch):
    _env(monkeypatch, DATABASE_URL="postgres://u:dbpass@postgres:5432/x",
         ORACLE_API_KEY="internal-key-value")
    rendered = repr(Config.from_env())
    assert "dbpass" not in rendered
    assert "internal-key-value" not in rendered


def _shield_client(oracle_api_key):
    from integrity_oracle.app import create_app
    from integrity_oracle.config import PhiBackstopMode
    from integrity_oracle.ratelimit import RateLimiter
    from integrity_oracle.state import AppState
    from integrity_oracle.stream import EventBroadcaster

    pool = MagicMock()
    mock_conn = AsyncMock()
    mock_tx = MagicMock()
    mock_conn.transaction = MagicMock(return_value=mock_tx)
    mock_tx.__aenter__ = AsyncMock(return_value=mock_tx)
    mock_tx.__aexit__ = AsyncMock(return_value=None)
    pool.acquire.return_value.__aenter__.return_value = mock_conn
    did = f"did:integrity:{'b' * 64}"
    mock_conn.fetchrow.return_value = {
        "id": did, "ed25519_pubkey": b"\x00" * 32, "eth_address": None,
        "verification_tier": 1, "last_nonce": 0, "created_at": None,
        "did_document": None,
    }
    config = MagicMock()
    config.telemetry_rate_limit_per_minute = 100
    config.registration_rate_limit_per_minute = 60
    config.phi_backstop_mode = PhiBackstopMode.REJECT
    config.oracle_api_key = oracle_api_key
    config.cors_allowed_origins = ["https://dash.example.com"]
    config.chain_id = 8453
    state = AppState(pool=pool, rate_limiter=RateLimiter(), config=config,
                     broadcaster=EventBroadcaster())
    return TestClient(create_app(state)), did


def test_shield_token_disabled_without_api_key():
    client, did = _shield_client(None)
    res = client.post("/v1/shield/policy-token", json={"did": did})
    assert res.status_code == 503


def test_shield_token_requires_internal_key():
    client, did = _shield_client("internal-key")
    assert client.post("/v1/shield/policy-token", json={"did": did}).status_code == 401
    assert client.post(
        "/v1/shield/policy-token", json={"did": did},
        headers={"Authorization": "Bearer wrong"},
    ).status_code == 401
    res = client.post(
        "/v1/shield/policy-token", json={"did": did, "ttl_seconds": 99999},
        headers={"Authorization": "Bearer internal-key"},
    )
    assert res.status_code == 200
    import time as _time

    assert res.json()["expires_at"] - int(_time.time()) <= 900  # ttl clamped server-side


def test_cors_no_wildcard_with_credentials():
    client, _ = _shield_client("internal-key")
    res = client.get("/healthz", headers={"Origin": "https://evil.example.com"})
    assert res.headers.get("access-control-allow-origin") != "*"
    res = client.get("/healthz", headers={"Origin": "https://dash.example.com"})
    assert res.headers.get("access-control-allow-origin") == "https://dash.example.com"


def test_otlp_plaintext_public_bind_refused_in_production(monkeypatch):
    from integrity_oracle.otlp import create_otlp_server

    monkeypatch.setenv("INTEGRITY_ENV", "production")
    with pytest.raises(ValueError):
        create_otlp_server(MagicMock(), port=0, host="[::]")


def test_config_production_requires_oracle_api_key(monkeypatch):
    _env(monkeypatch, INTEGRITY_ENV="production")
    with pytest.raises(ValueError):
        Config.from_env()
