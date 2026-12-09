"""Postgres and TimescaleDB persistence layer via asyncpg (port of `db.rs`).

Provides connection pool management, migration execution, typed rows,
and query functions matching the Rust oracle's sqlx storage engine.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import asyncpg


class RegisterAgentError(Exception):
    """Raised when registering an agent fails."""


class AgentAlreadyExistsError(RegisterAgentError):
    """Raised when an agent ID already exists in the database."""


class RegisterAgentWithHandleError(Exception):
    """Raised when registering an agent with an XNS handle fails."""


class AgentAlreadyExistsWithHandleError(RegisterAgentWithHandleError):
    pass


class HandleTakenError(RegisterAgentWithHandleError):
    pass


class ClaimXnsHandleError(Exception):
    """Raised when claiming an XNS handle fails."""


class XnsHandleTakenError(ClaimXnsHandleError):
    pass


class AgentAlreadyHasHandleError(ClaimXnsHandleError):
    pass


@dataclass(frozen=True, slots=True)
class AgentRow:
    id: str
    ed25519_pubkey: bytes | None
    eth_address: str | None
    verification_tier: int
    last_nonce: int
    created_at: datetime
    did_document: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class XnsHandleRow:
    agent_id: str
    handle: str
    claimed_at: datetime


@dataclass(frozen=True, slots=True)
class TelemetryEventRow:
    id: UUID
    agent_id: str
    nonce: int
    leaf_hash: bytes
    merkle_root_id: UUID | None
    leaf_index: int | None


@dataclass(frozen=True, slots=True)
class MerkleRootRow:
    id: UUID
    root_hash: bytes
    leaf_count: int
    tx_hash: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class AisAggregate:
    avg_variance: float = 0.0
    avg_hgi: float = 0.0
    sum_gpu_hours: float = 0.0
    penalty_ratio: float = 0.0
    zk_verified_event_ratio: float = 0.0
    event_count: int = 0
    compliance_observed_count: int = 0
    sacrifice_observed_count: int = 0


@dataclass(frozen=True, slots=True)
class MemoryAnchorRow:
    id: UUID
    profile_id: str
    agent_id: str
    session_id: str
    root_hash: str
    leaf_count: int
    idempotency_key: str
    metadata: dict[str, Any]
    anchored_at: datetime


async def create_pool(
    database_url: str,
    max_connections: int = 5,
    timeout: float = 5.0,
) -> asyncpg.Pool:
    """Create an asyncpg connection pool."""
    return await asyncpg.create_pool(
        dsn=database_url,
        min_size=1,
        max_size=max_connections,
        timeout=timeout,
    )


async def run_migrations(
    pool: asyncpg.Pool,
    migrations_dir: str | Path | None = None,
) -> None:
    """Run sequential .sql migrations against the database."""
    if migrations_dir is None:
        migrations_dir = Path(__file__).resolve().parents[2] / "backend" / "migrations"
    path = Path(migrations_dir)
    if not path.is_dir():
        raise FileNotFoundError(f"Migrations directory not found: {path}")

    sql_files = sorted(path.glob("*.sql"))
    async with pool.acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS _python_migrations (
                name TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
        applied = {
            row["name"]
            for row in await conn.fetch("SELECT name FROM _python_migrations")
        }
        for sql_file in sql_files:
            if sql_file.name in applied:
                continue
            content = sql_file.read_text(encoding="utf-8")
            async with conn.transaction():
                await conn.execute(content)
                await conn.execute(
                    "INSERT INTO _python_migrations (name) VALUES ($1)",
                    sql_file.name,
                )


async def register_agent(
    pool: asyncpg.Pool,
    id: str,
    ed25519_pubkey: bytes | None,
    eth_address: str | None,
    verification_tier: int,
    did_document: dict[str, Any] | None,
) -> AgentRow:
    query = """
    INSERT INTO agents (id, ed25519_pubkey, eth_address, verification_tier, did_document)
    VALUES ($1, $2, $3, $4, $5)
    RETURNING id, ed25519_pubkey, eth_address, verification_tier, last_nonce, created_at, did_document
    """
    doc_json = json.dumps(did_document) if did_document is not None else None
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                query, id, ed25519_pubkey, eth_address, verification_tier, doc_json
            )
            if row is None:
                raise RegisterAgentError("Insert did not return a row")
            return _parse_agent_row(row)
    except asyncpg.UniqueViolationError as e:
        raise AgentAlreadyExistsError(f"Agent {id} already exists") from e
    except asyncpg.PostgresError as e:
        raise RegisterAgentError(str(e)) from e


async def register_agent_with_handle(
    pool: asyncpg.Pool,
    id: str,
    ed25519_pubkey: bytes | None,
    eth_address: str | None,
    verification_tier: int,
    did_document: dict[str, Any] | None,
    handle: str,
) -> AgentRow:
    agent_query = """
    INSERT INTO agents (id, ed25519_pubkey, eth_address, verification_tier, did_document)
    VALUES ($1, $2, $3, $4, $5)
    RETURNING id, ed25519_pubkey, eth_address, verification_tier, last_nonce, created_at, did_document
    """
    handle_query = "INSERT INTO xns_handles (agent_id, handle) VALUES ($1, $2)"
    doc_json = json.dumps(did_document) if did_document is not None else None

    async with pool.acquire() as conn, conn.transaction():
        try:
            row = await conn.fetchrow(
                agent_query, id, ed25519_pubkey, eth_address, verification_tier, doc_json
            )
        except asyncpg.UniqueViolationError as e:
            raise AgentAlreadyExistsWithHandleError(f"Agent {id} already exists") from e

        if row is None:
            raise RegisterAgentWithHandleError("Insert failed")

        try:
            await conn.execute(handle_query, id, handle)
        except asyncpg.UniqueViolationError as e:
            constraint = e.constraint_name or ""
            if "handle" in constraint.lower():
                raise HandleTakenError(f"Handle {handle} is already taken") from e
            raise AgentAlreadyExistsWithHandleError(f"Agent {id} already registered") from e

        return _parse_agent_row(row)


async def claim_xns_handle(
    pool: asyncpg.Pool,
    agent_id: str,
    handle: str,
) -> XnsHandleRow:
    query = """
    INSERT INTO xns_handles (agent_id, handle)
    VALUES ($1, $2)
    RETURNING agent_id, handle, claimed_at
    """
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(query, agent_id, handle)
            if row is None:
                raise ClaimXnsHandleError("Insert did not return a row")
            return XnsHandleRow(
                agent_id=row["agent_id"],
                handle=row["handle"],
                claimed_at=row["claimed_at"],
            )
    except asyncpg.UniqueViolationError as e:
        constraint = (e.constraint_name or "").lower()
        if "handle" in constraint:
            raise XnsHandleTakenError(f"Handle {handle} already taken") from e
        raise AgentAlreadyHasHandleError(f"Agent {agent_id} already has a handle") from e


async def xns_handle_available(pool: asyncpg.Pool, handle: str) -> bool:
    query = "SELECT 1 FROM xns_handles WHERE lower(handle) = lower($1)"
    async with pool.acquire() as conn:
        val = await conn.fetchval(query, handle)
        return val is None


async def resolve_xns_handle(pool: asyncpg.Pool, handle: str) -> str | None:
    query = "SELECT agent_id FROM xns_handles WHERE lower(handle) = lower($1)"
    async with pool.acquire() as conn:
        val = await conn.fetchval(query, handle)
        return str(val) if val is not None else None


async def get_xns_handle_for_agent(pool: asyncpg.Pool, agent_id: str) -> str | None:
    query = "SELECT handle FROM xns_handles WHERE agent_id = $1"
    async with pool.acquire() as conn:
        val = await conn.fetchval(query, agent_id)
        return str(val) if val is not None else None


async def get_xns_handles_for_agents(
    pool: asyncpg.Pool,
    agent_ids: list[str],
) -> dict[str, str]:
    if not agent_ids:
        return {}
    query = "SELECT agent_id, handle FROM xns_handles WHERE agent_id = ANY($1)"
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, agent_ids)
        return {r["agent_id"]: r["handle"] for r in rows}


async def get_agent(pool: asyncpg.Pool, id: str) -> AgentRow | None:
    query = """
    SELECT id, ed25519_pubkey, eth_address, verification_tier, last_nonce, created_at, did_document
    FROM agents WHERE id = $1
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(query, id)
        return _parse_agent_row(row) if row is not None else None


async def insert_telemetry_event(
    pool: asyncpg.Pool,
    id: UUID,
    agent_id: str,
    nonce: int,
    leaf_hash: bytes,
    variance: float,
    hgi: float,
    gpu_hours: float,
    penalty: float,
    zk_verified: bool,
    merkle_root_id: UUID | None = None,
    leaf_index: int | None = None,
) -> None:
    query = """
    INSERT INTO telemetry_events
        (id, agent_id, nonce, leaf_hash, variance, hgi, gpu_hours, penalty, zk_verified, merkle_root_id, leaf_index)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
    """
    async with pool.acquire() as conn:
        await conn.execute(
            query,
            id,
            agent_id,
            nonce,
            leaf_hash,
            variance,
            hgi,
            gpu_hours,
            penalty,
            zk_verified,
            merkle_root_id,
            leaf_index,
        )


async def insert_otel_span(
    pool: asyncpg.Pool,
    id: UUID,
    agent_id: str,
    trace_id: str,
    span_id: str,
    parent_span_id: str | None,
    name: str,
    kind: str,
    start_time: datetime,
    end_time: datetime,
    status_code: str,
    attributes: dict[str, Any] | str,
    phi_flags: list[str] | None = None,
) -> None:
    query = """
    INSERT INTO otel_spans
        (id, agent_id, trace_id, span_id, parent_span_id, name, kind, start_time, end_time, status_code, attributes, phi_flags)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
    """
    attr_json = json.dumps(attributes) if isinstance(attributes, dict) else attributes
    async with pool.acquire() as conn:
        await conn.execute(
            query,
            id,
            agent_id,
            trace_id,
            span_id,
            parent_span_id,
            name,
            kind,
            start_time,
            end_time,
            status_code,
            attr_json,
            phi_flags,
        )


async def insert_otel_metric(
    pool: asyncpg.Pool,
    id: UUID,
    agent_id: str,
    name: str,
    description: str | None,
    unit: str | None,
    data_type: str,
    temporality: str,
    value: float,
    attributes: dict[str, Any] | str,
    start_time: datetime | None,
    time: datetime,
    evidence_tier: str,
    phi_flags: list[str] | None = None,
) -> None:
    query = """
    INSERT INTO otel_metrics
        (id, agent_id, name, description, unit, data_type, temporality, value, attributes, start_time, time, evidence_tier, phi_flags)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
    """
    attr_json = json.dumps(attributes) if isinstance(attributes, dict) else attributes
    async with pool.acquire() as conn:
        await conn.execute(
            query,
            id,
            agent_id,
            name,
            description,
            unit,
            data_type,
            temporality,
            value,
            attr_json,
            start_time,
            time,
            evidence_tier,
            phi_flags,
        )


async def insert_otel_log(
    pool: asyncpg.Pool,
    id: UUID,
    agent_id: str,
    event_name: str | None,
    severity_text: str | None,
    severity_number: int | None,
    body: str | None,
    attributes: dict[str, Any] | str,
    trace_id: str | None,
    span_id: str | None,
    time: datetime,
    evidence_tier: str,
    phi_flags: list[str] | None = None,
) -> None:
    query = """
    INSERT INTO otel_logs
        (id, agent_id, event_name, severity_text, severity_number, body, attributes, trace_id, span_id, time, evidence_tier, phi_flags)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
    """
    attr_json = json.dumps(attributes) if isinstance(attributes, dict) else attributes
    async with pool.acquire() as conn:
        await conn.execute(
            query,
            id,
            agent_id,
            event_name,
            severity_text,
            severity_number,
            body,
            attr_json,
            trace_id,
            span_id,
            time,
            evidence_tier,
            phi_flags,
        )


def _parse_agent_row(row: asyncpg.Record) -> AgentRow:
    raw_doc = row["did_document"]
    doc: dict[str, Any] | None = None
    if isinstance(raw_doc, str):
        try:
            doc = json.loads(raw_doc)
        except Exception:  # noqa: BLE001
            doc = None
    elif isinstance(raw_doc, dict):
        doc = raw_doc

    return AgentRow(
        id=row["id"],
        ed25519_pubkey=bytes(row["ed25519_pubkey"]) if row["ed25519_pubkey"] is not None else None,
        eth_address=row["eth_address"],
        verification_tier=row["verification_tier"],
        last_nonce=row["last_nonce"],
        created_at=row["created_at"],
        did_document=doc,
    )
