"""Runtime configuration loaded from environment variables (port of `config.rs`)."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from eth_account import Account
from eth_account.signers.local import LocalAccount

from integrity_oracle.transport_security import (
    parse_cors_origins,
    validate_database_url,
    validate_endpoint_url,
    validate_redis_url,
)
from integrity_oracle.scoring import (
    AisWeights,
    ZonePolicy,
    ZonePolicyMode,
    ZoneThresholds,
)


class PhiBackstopMode(Enum):
    REJECT = "reject"
    FLAG = "flag"
    OFF = "off"

    @classmethod
    def parse(cls, raw: str) -> PhiBackstopMode:
        normalized = raw.strip().lower()
        for member in cls:
            if member.value == normalized:
                return member
        raise ValueError(f"PHI_BACKSTOP_MODE must be one of reject|flag|off (got {raw!r})")


def parse_optional_api_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    trimmed = raw.strip()
    return trimmed if trimmed else None


def parse_ais_weights(raw: str | None) -> AisWeights:
    if raw is None:
        weights = AisWeights.default()
    else:
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) != 4:
            raise ValueError("AIS_WEIGHTS must be exactly 4 comma-separated floats: wE,wG,wS,wC")
        try:
            parsed = [float(p) for p in parts]
        except ValueError as exc:
            raise ValueError("AIS_WEIGHTS must contain valid floats") from exc
        weights = AisWeights(
            w_entropy=parsed[0],
            w_grounding=parsed[1],
            w_sacrifice=parsed[2],
            w_compliance=parsed[3],
        )
    weights.validate()
    return weights


def _parse_floats(name: str, raw: str, expected: int) -> list[float]:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != expected:
        raise ValueError(f"{name} must be exactly {expected} comma-separated floats")
    try:
        return [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"{name} must be exactly {expected} comma-separated floats") from exc


def _thresholds_from(values: list[float]) -> ZoneThresholds:
    return ZoneThresholds(yellow=values[0], green=values[1], recovery=values[2])


def parse_ais_zone_policy(
    mode: str | None,
    per_tier: str | None,
    relative: str | None,
    absolute: str | None,
) -> ZonePolicy:
    def _opt(raw: str | None) -> str | None:
        if raw is None:
            return None
        s = raw.strip()
        return s if s else None

    default = ZonePolicy.default()
    parsed_mode = default.mode
    if (name := _opt(mode)) is not None:
        try:
            parsed_mode = ZonePolicyMode.parse(name)
        except ValueError as exc:
            raise ValueError(f"AIS_ZONE_POLICY: {exc}") from exc

    parsed_per_tier = list(default.per_tier)
    if (raw_pt := _opt(per_tier)) is not None:
        values = _parse_floats("AIS_ZONE_PER_TIER_THRESHOLDS", raw_pt, 12)
        for tier in range(4):
            parsed_per_tier[tier] = _thresholds_from(values[tier * 3 : tier * 3 + 3])

    parsed_relative = default.relative
    if (raw_rel := _opt(relative)) is not None:
        parsed_relative = _thresholds_from(_parse_floats("AIS_ZONE_RELATIVE_FRACTIONS", raw_rel, 3))

    parsed_absolute = default.absolute
    if (raw_abs := _opt(absolute)) is not None:
        parsed_absolute = _thresholds_from(
            _parse_floats("AIS_ZONE_ABSOLUTE_THRESHOLDS", raw_abs, 3)
        )

    policy = ZonePolicy(
        mode=parsed_mode,
        per_tier=(
            parsed_per_tier[0],
            parsed_per_tier[1],
            parsed_per_tier[2],
            parsed_per_tier[3],
        ),
        relative=parsed_relative,
        absolute=parsed_absolute,
    )
    try:
        policy.validate()
    except ValueError as exc:
        raise ValueError(f"AIS zone policy is invalid: {exc}") from exc
    return policy


def parse_kyc_provider_keys(raw: str) -> dict[str, bytes]:
    keys: dict[str, bytes] = {}
    if not raw.strip():
        return keys
    for entry in raw.split(","):
        stripped = entry.strip()
        if "=" not in stripped:
            raise ValueError(
                f"malformed KYC_PROVIDER_KEYS entry {entry!r}, expected provider=hex-key"
            )
        provider_raw, key_hex = stripped.split("=", 1)
        provider = provider_raw.strip().lower()
        if not provider or not all(
            c.isascii() and (c.islower() or c.isdigit() or c in "-_") for c in provider
        ):
            raise ValueError(f"invalid KYC provider id {provider!r}")
        hex_str = key_hex.strip()
        hex_str = hex_str.removeprefix("0x")
        try:
            decoded = bytes.fromhex(hex_str)
        except ValueError as exc:
            raise ValueError(f"KYC provider {provider!r} has a non-hex public key") from exc
        if len(decoded) != 32:
            raise ValueError(f"KYC provider {provider!r} key must be exactly 32 bytes")
        if provider in keys:
            raise ValueError(f"duplicate KYC provider id {provider!r}")
        keys[provider] = decoded
    return keys


def parse_attester_key(raw: str | None) -> LocalAccount | None:
    if raw is None or not raw.strip():
        return None
    key_str = raw.strip()
    try:
        return Account.from_key(key_str)
    except Exception as exc:
        raise ValueError(
            "ATTESTER_PRIVATE_KEY must be a 32-byte hex secp256k1 private key"
        ) from exc


def parse_bool_env(name: str, raw: str | None, default: bool) -> bool:
    """Boolean env var (mirrors Rust `parse_bool_env`): unset/blank => default;
    true/false/1/0/yes/no accepted; anything else is a startup error."""
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in ("true", "1", "yes"):
        return True
    if value in ("false", "0", "no"):
        return False
    raise ValueError(f"{name} must be true or false")


def invite_token_digest(raw: str | None) -> str | None:
    """SHA-256 hex digest of the registration invite token; the secret itself is
    never stored. Unset/blank => None (invite path disabled)."""
    if raw is None or not raw.strip():
        return None
    return hashlib.sha256(raw.strip().encode("utf-8")).hexdigest()


@dataclass
class Config:
    # repr=False on every credential-bearing field: a logged Config must never
    # print the database password, Redis password, or internal API key.
    database_url: str = field(repr=False)
    redis_url: str | None = field(repr=False)
    rpc_url: str
    chain_id: int
    bind_addr: str
    otlp_grpc_addr: str
    deployments_file: Path
    ais_weights: AisWeights
    ais_zone_policy: ZonePolicy
    reporting_period_days: int
    anchor_stale_penalty_bps: int
    telemetry_rate_limit_per_minute: int
    registration_rate_limit_per_minute: int
    phi_backstop_mode: PhiBackstopMode
    # REGISTRATION_RATE_LIMIT_PER_IP_PER_MINUTE, default 10 (per client IP).
    registration_rate_limit_per_ip_per_minute: int = 10
    # ORACLE_REQUIRE_IDENTITY_DOC, default True: bare off-chain registration
    # (no valid DID document, handle, or invite token) is refused with 403.
    oracle_require_identity_doc: bool = True
    # SHA-256 digest of ORACLE_REGISTRATION_INVITE_TOKEN; never the token itself.
    oracle_registration_invite_token_sha256: str | None = field(default=None, repr=False)
    kyc_provider_keys: dict[str, bytes] = field(default_factory=dict)
    oracle_api_key: str | None = field(default=None, repr=False)
    cors_allowed_origins: list[str] = field(default_factory=lambda: ["*"])
    otlp_tls_cert_file: str | None = None
    otlp_tls_key_file: str | None = field(default=None, repr=False)
    agent_directory_finalized: bool = False
    shield_witness_dids: set[str] = field(default_factory=set)
    attester: LocalAccount | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> Config:
        database_url = os.environ.get("DATABASE_URL")
        if not database_url:
            raise ValueError("required environment variable DATABASE_URL is not set")

        redis_raw = os.environ.get("REDIS_URL")
        redis_url = redis_raw.strip() if redis_raw and redis_raw.strip() else None
        rpc_url = os.environ.get("RPC_URL", "http://localhost:8545")
        # Secure transport, fail-closed at startup: plaintext only to
        # loopback/private/compose hosts (see transport_security.py).
        validate_database_url(database_url)
        if redis_url:
            validate_redis_url(redis_url)
        validate_endpoint_url(rpc_url, name="RPC_URL", allow_sensitive_query=True)
        cors_allowed_origins = parse_cors_origins(os.environ.get("CORS_ALLOWED_ORIGINS"))
        from integrity_oracle.transport_security import is_production_env

        if is_production_env() and not parse_optional_api_key(os.environ.get("ORACLE_API_KEY")):
            raise ValueError(
                "ORACLE_API_KEY must be set in production (internal endpoints and "
                "OTLP auth are open without it)"
            )

        try:
            chain_id = int(os.environ.get("CHAIN_ID", "31337"))
        except ValueError as exc:
            raise ValueError("CHAIN_ID must be a valid integer") from exc

        bind_addr = os.environ.get("BIND_ADDR", "0.0.0.0:8080")
        otlp_grpc_addr = os.environ.get("OTLP_GRPC_ADDR", "0.0.0.0:4317")
        deployments_file = Path(os.environ.get("DEPLOYMENTS_FILE", "../deployments.local.json"))

        ais_weights = parse_ais_weights(os.environ.get("AIS_WEIGHTS"))
        ais_zone_policy = parse_ais_zone_policy(
            os.environ.get("AIS_ZONE_POLICY"),
            os.environ.get("AIS_ZONE_PER_TIER_THRESHOLDS"),
            os.environ.get("AIS_ZONE_RELATIVE_FRACTIONS"),
            os.environ.get("AIS_ZONE_ABSOLUTE_THRESHOLDS"),
        )

        try:
            reporting_period_days = int(os.environ.get("AIS_REPORTING_PERIOD_DAYS", "30"))
        except ValueError as exc:
            raise ValueError("AIS_REPORTING_PERIOD_DAYS must be a valid integer") from exc
        if reporting_period_days <= 0:
            raise ValueError("AIS_REPORTING_PERIOD_DAYS must be greater than zero")

        try:
            anchor_stale_penalty_bps = int(os.environ.get("AIS_ANCHOR_STALE_PENALTY_BPS", "0"))
        except ValueError as exc:
            raise ValueError(
                "AIS_ANCHOR_STALE_PENALTY_BPS must be an integer between 0 and 10000"
            ) from exc
        if not (0 <= anchor_stale_penalty_bps <= 10_000):
            raise ValueError("AIS_ANCHOR_STALE_PENALTY_BPS must be between 0 and 10000")

        phi_backstop_mode = PhiBackstopMode.parse(os.environ.get("PHI_BACKSTOP_MODE", "reject"))

        try:
            telemetry_rl = int(os.environ.get("TELEMETRY_RATE_LIMIT_PER_MINUTE", "60"))
        except ValueError as exc:
            raise ValueError("TELEMETRY_RATE_LIMIT_PER_MINUTE must be a valid integer") from exc

        try:
            reg_rl = int(os.environ.get("REGISTRATION_RATE_LIMIT_PER_MINUTE", "30"))
        except ValueError as exc:
            raise ValueError("REGISTRATION_RATE_LIMIT_PER_MINUTE must be a valid integer") from exc

        try:
            reg_ip_rl = int(os.environ.get("REGISTRATION_RATE_LIMIT_PER_IP_PER_MINUTE", "10"))
        except ValueError as exc:
            raise ValueError(
                "REGISTRATION_RATE_LIMIT_PER_IP_PER_MINUTE must be a valid integer"
            ) from exc
        require_identity_doc = parse_bool_env(
            "ORACLE_REQUIRE_IDENTITY_DOC",
            os.environ.get("ORACLE_REQUIRE_IDENTITY_DOC"),
            True,
        )
        invite_digest = invite_token_digest(
            os.environ.get("ORACLE_REGISTRATION_INVITE_TOKEN")
        )

        kyc_provider_keys = parse_kyc_provider_keys(os.environ.get("KYC_PROVIDER_KEYS", ""))
        shield_witness_dids = {
            s.strip() for s in os.environ.get("SHIELD_WITNESS_DIDS", "").split(",") if s.strip()
        }

        finalized_raw = os.environ.get("AGENT_DIRECTORY_FINALIZED", "false").strip().lower()
        if finalized_raw == "true":
            agent_directory_finalized = True
        elif finalized_raw == "false":
            agent_directory_finalized = False
        else:
            raise ValueError("AGENT_DIRECTORY_FINALIZED must be true or false")

        return cls(
            database_url=database_url,
            redis_url=redis_url,
            rpc_url=rpc_url,
            chain_id=chain_id,
            bind_addr=bind_addr,
            otlp_grpc_addr=otlp_grpc_addr,
            deployments_file=deployments_file,
            ais_weights=ais_weights,
            ais_zone_policy=ais_zone_policy,
            reporting_period_days=reporting_period_days,
            anchor_stale_penalty_bps=anchor_stale_penalty_bps,
            telemetry_rate_limit_per_minute=telemetry_rl,
            registration_rate_limit_per_minute=reg_rl,
            registration_rate_limit_per_ip_per_minute=reg_ip_rl,
            oracle_require_identity_doc=require_identity_doc,
            oracle_registration_invite_token_sha256=invite_digest,
            phi_backstop_mode=phi_backstop_mode,
            kyc_provider_keys=kyc_provider_keys,
            oracle_api_key=parse_optional_api_key(os.environ.get("ORACLE_API_KEY")),
            agent_directory_finalized=agent_directory_finalized,
            shield_witness_dids=shield_witness_dids,
            attester=parse_attester_key(os.environ.get("ATTESTER_PRIVATE_KEY")),
            cors_allowed_origins=cors_allowed_origins,
            otlp_tls_cert_file=os.environ.get("OTLP_TLS_CERT_FILE") or None,
            otlp_tls_key_file=os.environ.get("OTLP_TLS_KEY_FILE") or None,
        )

    @classmethod
    def from_env_for_test(cls, rpc_url: str, database_url: str, redis_url: str) -> Config:
        return cls(
            database_url=database_url,
            redis_url=redis_url,
            rpc_url=rpc_url,
            chain_id=31337,
            bind_addr="127.0.0.1:0",
            otlp_grpc_addr="127.0.0.1:0",
            deployments_file=Path("../deployments.local.json"),
            ais_weights=AisWeights.default(),
            ais_zone_policy=ZonePolicy.default(),
            reporting_period_days=30,
            anchor_stale_penalty_bps=0,
            telemetry_rate_limit_per_minute=60,
            registration_rate_limit_per_minute=30,
            registration_rate_limit_per_ip_per_minute=10,
            oracle_require_identity_doc=True,
            oracle_registration_invite_token_sha256=None,
            phi_backstop_mode=PhiBackstopMode.REJECT,
            kyc_provider_keys={},
            oracle_api_key=None,
            agent_directory_finalized=False,
            shield_witness_dids=set(),
            attester=None,
        )
