"""Postgres persistence via asyncpg, matching db.rs.

Interoperable with sqlx migrations in backend/migrations.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from uuid import UUID, uuid4

import asyncpg

logger = logging.getLogger(__name__)

AGENT_COLUMNS = "id, ed25519_pubkey, eth_address, verification_tier, last_nonce, created_at, did_document"


class DbError(Exception):
    """Base exception for database errors."""


class AlreadyExistsError(DbError):
    """Entity already exists."""


class RegistrationConflictError(DbError):
    """Registration conflict error."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind  # "key_mismatch", "handle_taken", or "already_has_handle"


class InsertTelemetryError(DbError):
    """Telemetry insertion error."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind  # "agent_not_found", "nonce_replay", "content_hash_conflict"


@dataclass
class AgentRow:
    id: str
    ed25519_pubkey: bytes | None
    eth_address: str | None
    verification_tier: int
    last_nonce: int
    created_at: datetime
    did_document: dict[str, Any] | None


@dataclass
class TelemetryEventRow:
    id: UUID
    agent_id: str
    nonce: int
    leaf_hash: bytes
    merkle_root_id: UUID | None
    leaf_index: int | None


@dataclass
class MerkleRootRow:
    id: UUID
    root_hash: bytes
    leaf_count: int
    tx_hash: str | None
    created_at: datetime


@dataclass
class AisAggregate:
    event_count: int
    sum_integrity_weight: float
    sum_latency: int
    sum_intent_alignment: float
    sum_adversarial_robustness: float
    sum_verifiable_compute: float
    sum_grounding_score: float
    first_event_at: datetime | None
    last_event_at: datetime | None


@dataclass
class XnsHandleRow:
    handle: str
    agent_id: str
    claimed_at: datetime


@dataclass
class MemoryAnchorRow:
    id: UUID
    profile_id: str
    agent_id: str
    root_hash: str
    previous_root_hash: str | None
    merkle_tree_cid: str | None
    anchored_at: datetime
    tx_hash: str | None


@dataclass
class AgentListRow:
    id: str
    verification_tier: int
    created_at: datetime
    sovereign_agent: str | None
    state_anchor: str | None
    reputation_registry: str | None
    slasher: str | None
    verifier_registry: str | None
    compliance_gate: str | None
    agent_profile: str | None
    eth_address: str | None = None
    did_document: dict[str, Any] | None = None

    @property
    def tenant_id(self) -> str | None:
        doc = self.did_document or {}
        for key in ("tenant_id", "tenantId", "tenant"):
            value = doc.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None


@dataclass
class AgentPrimitivesRow:
    agent_id: str
    chain_id: int
    sovereign_agent: str
    state_anchor: str
    reputation_registry: str
    slasher: str
    verifier_registry: str
    compliance_gate: str
    agent_profile: str
    resolved_at: datetime


@dataclass
class UnregisteredAgentRow:
    id: str
    created_at: datetime


@dataclass
class AgentOnchainRecordRow:
    agent_id: str
    chain_id: int
    registry_address: str
    pubkey: bytes
    guardian: str
    actor: str | None
    domain_id: str
    uri: str
    registered_at: int
    retired_at: int | None
    proof_kind: int
    synced_block: int
    synced_at: datetime


@dataclass
class NewAgentOnchainRecord:
    agent_id: str
    chain_id: int
    registry_address: str
    pubkey: bytes
    guardian: str
    actor: str | None
    domain_id: str
    uri: str
    registered_at: int
    retired_at: int | None
    proof_kind: int
    synced_block: int


@dataclass
class ShieldObsRecord:
    device_id: str
    sequence: int
    executions_witnessed: int
    executions_suppressed: int
    window_end: datetime
    is_target: bool


async def create_pool(database_url: str, max_connections: int = 5) -> asyncpg.Pool:
    """Creates a connection pool to Postgres.

    A public host without sslmode=require+ is refused (transport_security);
    when sslmode is present it is passed to asyncpg explicitly so TLS is
    actually negotiated per the mode, never silently downgraded.
    """
    from urllib.parse import parse_qsl, urlparse

    from integrity_oracle.transport_security import validate_database_url

    validate_database_url(database_url)
    sslmode = dict(parse_qsl(urlparse(database_url).query)).get("sslmode")
    kwargs: dict = {}
    if sslmode:
        kwargs["ssl"] = sslmode
    return await asyncpg.create_pool(
        database_url,
        min_size=1,
        max_size=max_connections,
        timeout=5.0,
        **kwargs,
    )


async def close_pool(pool: asyncpg.Pool | None) -> None:
    """Closes the connection pool."""
    if pool is not None:
        await pool.close()


create_db_pool = create_pool
close_db_pool = close_pool


async def run_migrations(pool: asyncpg.Pool, migrations_dir: Path | str | None = None) -> None:
    """Executes SQL migrations interoperably with sqlx's _sqlx_migrations table."""
    if migrations_dir is None:
        migrations_dir = Path(__file__).parent.parent.parent / "backend" / "migrations"
    migrations_path = Path(migrations_dir)

    async with pool.acquire() as conn:
        # Create _sqlx_migrations table matching sqlx format if not exists
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS _sqlx_migrations (
                version BIGINT PRIMARY KEY,
                description TEXT NOT NULL,
                installed_on TIMESTAMPTZ NOT NULL DEFAULT now(),
                success BOOLEAN NOT NULL,
                checksum BYTEA NOT NULL,
                execution_time BIGINT NOT NULL
            );
            """
        )

        rows = await conn.fetch("SELECT version FROM _sqlx_migrations WHERE success = TRUE")
        applied_versions = {r["version"] for r in rows}

        migration_files = sorted(migrations_path.glob("*.sql"))
        for mf in migration_files:
            stem = mf.stem
            parts = stem.split("_", 1)
            try:
                version = int(parts[0])
            except ValueError:
                continue

            if version in applied_versions:
                continue

            description = parts[1] if len(parts) > 1 else ""
            content = mf.read_text(encoding="utf-8")
            checksum = hashlib.sha384(content.encode("utf-8")).digest()

            logger.info("Applying migration %04d: %s", version, description)
            start_time = datetime.now(timezone.utc)
            async with conn.transaction():
                await conn.execute(content)
                execution_time = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1_000_000_000)
                await conn.execute(
                    """
                    INSERT INTO _sqlx_migrations (version, description, success, checksum, execution_time)
                    VALUES ($1, $2, TRUE, $3, $4)
                    ON CONFLICT (version) DO UPDATE
                    SET success = TRUE, execution_time = EXCLUDED.execution_time;
                    """,
                    version,
                    description,
                    checksum,
                    execution_time,
                )


def _row_to_agent(row: asyncpg.Record) -> AgentRow:
    did_doc = row["did_document"]
    if isinstance(did_doc, str):
        did_doc = json.loads(did_doc)
    return AgentRow(
        id=row["id"],
        ed25519_pubkey=bytes(row["ed25519_pubkey"]) if row["ed25519_pubkey"] is not None else None,
        eth_address=row["eth_address"],
        verification_tier=row["verification_tier"],
        last_nonce=row["last_nonce"],
        created_at=row["created_at"],
        did_document=did_doc,
    )


async def register_agent(
    pool: asyncpg.Pool,
    agent_id: str,
    ed25519_pubkey: bytes | None,
    eth_address: str | None,
    verification_tier: int,
    did_document: dict[str, Any] | None,
) -> AgentRow:
    doc_json = json.dumps(did_document) if did_document is not None else None
    query = """
        INSERT INTO agents (id, ed25519_pubkey, eth_address, verification_tier, did_document)
        VALUES ($1, $2, $3, $4, $5::jsonb)
        RETURNING id, ed25519_pubkey, eth_address, verification_tier, last_nonce, created_at, did_document
    """
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(query, agent_id, ed25519_pubkey, eth_address, verification_tier, doc_json)
            return _row_to_agent(row)
    except asyncpg.UniqueViolationError as e:
        raise AlreadyExistsError("agent already registered") from e


async def claim_xns_handle(pool: asyncpg.Pool, handle: str, agent_id: str) -> XnsHandleRow:
    norm_handle = handle.lower()
    query = """
        INSERT INTO xns_handles (handle, agent_id)
        VALUES ($1, $2)
        RETURNING handle, agent_id, claimed_at
    """
    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(query, norm_handle, agent_id)
            return XnsHandleRow(
                handle=row["handle"],
                agent_id=row["agent_id"],
                claimed_at=row["claimed_at"],
            )
    except asyncpg.UniqueViolationError as e:
        raise RegistrationConflictError("handle_taken") from e


async def xns_handle_available(pool: asyncpg.Pool, handle: str) -> bool:
    norm = handle.lower()
    async with pool.acquire() as conn:
        val = await conn.fetchval("SELECT 1 FROM xns_handles WHERE handle = $1", norm)
        return val is None


async def resolve_xns_handle(pool: asyncpg.Pool, handle: str) -> str | None:
    norm = handle.lower()
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT agent_id FROM xns_handles WHERE handle = $1", norm)


async def get_xns_handle_for_agent(pool: asyncpg.Pool, agent_id: str) -> str | None:
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT handle FROM xns_handles WHERE agent_id = $1", agent_id)


async def list_agents(pool: asyncpg.Pool) -> list[AgentListRow]:
    """Every registered agent, newest first, with its DID document and latest primitives.

    The tenant an agent registered into lives in ``did_document`` (there is no
    separate column), so the caller filters on it rather than inventing a
    second source of truth.
    """
    query = """
        SELECT a.id, a.verification_tier, a.created_at, a.eth_address, a.did_document,
               p.sovereign_agent, p.state_anchor, p.reputation_registry, p.slasher,
               p.verifier_registry, p.compliance_gate, p.agent_profile
        FROM agents a
        LEFT JOIN LATERAL (
            SELECT * FROM agent_primitives ap
            WHERE ap.agent_id = a.id
            ORDER BY ap.resolved_at DESC
            LIMIT 1
        ) p ON true
        ORDER BY a.created_at DESC
    """
    fields = AgentListRow.__dataclass_fields__
    async with pool.acquire() as conn:
        rows = await conn.fetch(query)
    result: list[AgentListRow] = []
    for row in rows:
        values = {name: row[name] for name in fields if name in row}
        doc = values.get("did_document")
        if isinstance(doc, str):
            values["did_document"] = json.loads(doc)
        result.append(AgentListRow(**values))
    return result


async def get_agent(pool: asyncpg.Pool, agent_id: str) -> AgentRow | None:
    query = f"SELECT {AGENT_COLUMNS} FROM agents WHERE id = $1"
    async with pool.acquire() as conn:
        row = await conn.fetchrow(query, agent_id)
        return _row_to_agent(row) if row else None


async def register_agent_offchain(
    pool: asyncpg.Pool,
    agent_id: str,
    ed25519_pubkey: bytes,
    did_document: dict[str, Any] | None = None,
    handle: str | None = None,
) -> tuple[AgentRow, str]:
    """Registers agent off-chain, returning (AgentRow, outcome) where outcome is 'created', 'already_registered', or 'key_attached'."""
    doc_json = json.dumps(did_document) if did_document is not None else None
    offchain_tier = 1

    async with pool.acquire() as conn:
        async with conn.transaction():
            existing = await conn.fetchrow(f"SELECT {AGENT_COLUMNS} FROM agents WHERE id = $1 FOR UPDATE", agent_id)
            if existing is None:
                row = await conn.fetchrow(
                    f"INSERT INTO agents (id, ed25519_pubkey, eth_address, verification_tier, did_document) "
                    f"VALUES ($1, $2, NULL, $3, $4::jsonb) RETURNING {AGENT_COLUMNS}",
                    agent_id,
                    ed25519_pubkey,
                    offchain_tier,
                    doc_json,
                )
                outcome = "created"
            else:
                curr_key = bytes(existing["ed25519_pubkey"]) if existing["ed25519_pubkey"] is not None else None
                if curr_key == ed25519_pubkey:
                    row = await conn.fetchrow(
                        f"UPDATE agents SET verification_tier = GREATEST(verification_tier, $2) "
                        f"WHERE id = $1 RETURNING {AGENT_COLUMNS}",
                        agent_id,
                        offchain_tier,
                    )
                    outcome = "already_registered"
                elif curr_key is None:
                    row = await conn.fetchrow(
                        f"UPDATE agents SET ed25519_pubkey = $2, "
                        f"verification_tier = GREATEST(verification_tier, $4), "
                        f"did_document = COALESCE(did_document, $3::jsonb) "
                        f"WHERE id = $1 RETURNING {AGENT_COLUMNS}",
                        agent_id,
                        ed25519_pubkey,
                        doc_json,
                        offchain_tier,
                    )
                    outcome = "key_attached"
                else:
                    raise RegistrationConflictError("key_mismatch")

            if handle:
                norm_h = handle.lower()
                existing_h = await conn.fetchrow("SELECT handle, agent_id FROM xns_handles WHERE handle = $1", norm_h)
                if existing_h and existing_h["agent_id"] != agent_id:
                    raise RegistrationConflictError("handle_taken")
                if not existing_h:
                    try:
                        await conn.execute("INSERT INTO xns_handles (handle, agent_id) VALUES ($1, $2)", norm_h, agent_id)
                    except asyncpg.UniqueViolationError:
                        raise RegistrationConflictError("already_has_handle")

            return _row_to_agent(row), outcome


async def upsert_agent_primitives(
    pool: asyncpg.Pool,
    agent_id: str,
    chain_id: int,
    sovereign_agent: str,
    state_anchor: str,
    reputation_registry: str,
    slasher: str,
    verifier_registry: str,
    compliance_gate: str,
    agent_profile: str,
) -> None:
    query = """
        INSERT INTO agent_primitives (
            agent_id, chain_id, sovereign_agent, state_anchor, reputation_registry,
            slasher, verifier_registry, compliance_gate, agent_profile, resolved_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, now())
        ON CONFLICT (agent_id, chain_id) DO UPDATE SET
            sovereign_agent = EXCLUDED.sovereign_agent,
            state_anchor = EXCLUDED.state_anchor,
            reputation_registry = EXCLUDED.reputation_registry,
            slasher = EXCLUDED.slasher,
            verifier_registry = EXCLUDED.verifier_registry,
            compliance_gate = EXCLUDED.compliance_gate,
            agent_profile = EXCLUDED.agent_profile,
            resolved_at = now()
    """
    async with pool.acquire() as conn:
        await conn.execute(
            query,
            agent_id,
            chain_id,
            sovereign_agent.lower(),
            state_anchor.lower(),
            reputation_registry.lower(),
            slasher.lower(),
            verifier_registry.lower(),
            compliance_gate.lower(),
            agent_profile.lower(),
        )


async def get_agent_primitives_on_chain(
    pool: asyncpg.Pool, agent_id: str, chain_id: int
) -> AgentPrimitivesRow | None:
    query = """
        SELECT agent_id, chain_id, sovereign_agent, state_anchor, reputation_registry,
               slasher, verifier_registry, compliance_gate, agent_profile, resolved_at
        FROM agent_primitives
        WHERE agent_id = $1 AND chain_id = $2
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(query, agent_id, chain_id)
        if not row:
            return None
        return AgentPrimitivesRow(
            agent_id=row["agent_id"],
            chain_id=row["chain_id"],
            sovereign_agent=row["sovereign_agent"],
            state_anchor=row["state_anchor"],
            reputation_registry=row["reputation_registry"],
            slasher=row["slasher"],
            verifier_registry=row["verifier_registry"],
            compliance_gate=row["compliance_gate"],
            agent_profile=row["agent_profile"],
            resolved_at=row["resolved_at"],
        )


async def insert_telemetry_event(
    pool: asyncpg.Pool,
    event_id: UUID,
    agent_id: str,
    nonce: int,
    leaf_hash: bytes,
    metrics: dict[str, Any],
    content_hash: bytes | None = None,
    event_time: datetime | None = None,
) -> TelemetryEventRow:
    async with pool.acquire() as conn:
        async with conn.transaction():
            agent = await conn.fetchrow("SELECT last_nonce FROM agents WHERE id = $1 FOR UPDATE", agent_id)
            if not agent:
                raise InsertTelemetryError("agent_not_found")
            if nonce <= agent["last_nonce"]:
                raise InsertTelemetryError("nonce_replay")

            if content_hash is not None:
                dup = await conn.fetchval(
                    "SELECT 1 FROM telemetry_events WHERE agent_id = $1 AND content_hash = $2",
                    agent_id,
                    content_hash,
                )
                if dup:
                    raise InsertTelemetryError("content_hash_conflict")

            ev_time = event_time or datetime.now(timezone.utc)
            await conn.execute(
                """
                INSERT INTO telemetry_events (
                    id, agent_id, nonce, leaf_hash, content_hash,
                    integrity_weight, latency, intent_alignment,
                    adversarial_robustness, verifiable_compute, grounding_score,
                    phi_detected, phi_blocked, created_at, event_time
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, now(), $14)
                """,
                event_id,
                agent_id,
                nonce,
                leaf_hash,
                content_hash,
                float(metrics.get("integrity_weight", 1.0)),
                int(metrics.get("latency", 0)),
                float(metrics.get("intent_alignment", 1.0)),
                float(metrics.get("adversarial_robustness", 1.0)),
                float(metrics.get("verifiable_compute", 1.0)),
                float(metrics.get("grounding_score", 1.0)),
                bool(metrics.get("phi_detected", False)),
                bool(metrics.get("phi_blocked", False)),
                ev_time,
            )

            await conn.execute("UPDATE agents SET last_nonce = $2 WHERE id = $1", agent_id, nonce)

            return TelemetryEventRow(
                id=event_id,
                agent_id=agent_id,
                nonce=nonce,
                leaf_hash=leaf_hash,
                merkle_root_id=None,
                leaf_index=None,
            )


async def aggregate_for_ais(
    pool: asyncpg.Pool, agent_id: str, since: datetime | None = None
) -> AisAggregate:
    query = """
        SELECT
            COUNT(*)::bigint AS event_count,
            COALESCE(SUM(integrity_weight), 0.0) AS sum_integrity_weight,
            COALESCE(SUM(latency), 0)::bigint AS sum_latency,
            COALESCE(SUM(intent_alignment), 0.0) AS sum_intent_alignment,
            COALESCE(SUM(adversarial_robustness), 0.0) AS sum_adversarial_robustness,
            COALESCE(SUM(verifiable_compute), 0.0) AS sum_verifiable_compute,
            COALESCE(SUM(grounding_score), 0.0) AS sum_grounding_score,
            MIN(event_time) AS first_event_at,
            MAX(event_time) AS last_event_at
        FROM telemetry_events
        WHERE agent_id = $1 AND ($2::timestamptz IS NULL OR event_time >= $2)
    """
    async with pool.acquire() as conn:
        r = await conn.fetchrow(query, agent_id, since)
        return AisAggregate(
            event_count=int(r["event_count"]),
            sum_integrity_weight=float(r["sum_integrity_weight"]),
            sum_latency=int(r["sum_latency"]),
            sum_intent_alignment=float(r["sum_intent_alignment"]),
            sum_adversarial_robustness=float(r["sum_adversarial_robustness"]),
            sum_verifiable_compute=float(r["sum_verifiable_compute"]),
            sum_grounding_score=float(r["sum_grounding_score"]),
            first_event_at=r["first_event_at"],
            last_event_at=r["last_event_at"],
        )


async def issue_dns_challenge(
    pool: asyncpg.Pool, agent_id: str, challenge_type: str, subject: str, nonce: str, expires_at: datetime
) -> UUID:
    query = """
        INSERT INTO verification_challenges (agent_id, challenge_type, subject, nonce, expires_at)
        VALUES ($1, $2, $3, $4, $5)
        RETURNING id
    """
    async with pool.acquire() as conn:
        return await conn.fetchval(query, agent_id, challenge_type, subject, nonce, expires_at)


async def get_active_dns_challenge(
    pool: asyncpg.Pool, agent_id: str, challenge_type: str, subject: str
) -> dict[str, Any] | None:
    query = """
        SELECT id, nonce, expires_at
        FROM verification_challenges
        WHERE agent_id = $1 AND challenge_type = $2 AND subject = $3
          AND consumed_at IS NULL AND expires_at > now()
        ORDER BY created_at DESC
        LIMIT 1
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(query, agent_id, challenge_type, subject)
        return dict(row) if row else None


async def consume_dns_challenge(pool: asyncpg.Pool, challenge_id: UUID) -> None:
    async with pool.acquire() as conn:
        await conn.execute("UPDATE verification_challenges SET consumed_at = now() WHERE id = $1", challenge_id)


async def record_identity_verification(
    pool: asyncpg.Pool,
    agent_id: str,
    verification_type: str,
    subject: str,
    tier: int,
    evidence: dict[str, Any],
    expires_at: datetime | None,
) -> UUID:
    query = """
        INSERT INTO identity_verifications (
            agent_id, verification_type, subject, tier, evidence, expires_at
        ) VALUES ($1, $2, $3, $4, $5::jsonb, $6)
        RETURNING id
    """
    async with pool.acquire() as conn:
        return await conn.fetchval(
            query,
            agent_id,
            verification_type,
            subject,
            tier,
            json.dumps(evidence),
            expires_at,
        )


async def active_verification_tiers(pool: asyncpg.Pool, agent_id: str) -> list[int]:
    query = """
        SELECT tier FROM identity_verifications
        WHERE agent_id = $1 AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, agent_id)
        return [r["tier"] for r in rows]


async def effective_verification_tier(pool: asyncpg.Pool, agent_id: str) -> int:
    agent = await get_agent(pool, agent_id)
    if not agent:
        return 1
    tiers = await active_verification_tiers(pool, agent_id)
    return max([agent.verification_tier] + tiers) if tiers else agent.verification_tier


async def upsert_agent_onchain_record(pool: asyncpg.Pool, rec: NewAgentOnchainRecord) -> AgentOnchainRecordRow:
    query = """
        INSERT INTO agent_onchain_records (
            agent_id, chain_id, registry_address, pubkey, guardian, actor,
            domain_id, uri, registered_at, retired_at, proof_kind, synced_block, synced_at
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, now())
        ON CONFLICT (agent_id, chain_id) DO UPDATE SET
            registry_address = EXCLUDED.registry_address,
            pubkey = EXCLUDED.pubkey,
            guardian = EXCLUDED.guardian,
            actor = EXCLUDED.actor,
            domain_id = EXCLUDED.domain_id,
            uri = EXCLUDED.uri,
            registered_at = EXCLUDED.registered_at,
            retired_at = EXCLUDED.retired_at,
            proof_kind = EXCLUDED.proof_kind,
            synced_block = EXCLUDED.synced_block,
            synced_at = now()
        RETURNING agent_id, chain_id, registry_address, pubkey, guardian, actor,
                  domain_id, uri, registered_at, retired_at, proof_kind, synced_block, synced_at
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            query,
            rec.agent_id,
            rec.chain_id,
            rec.registry_address.lower(),
            rec.pubkey,
            rec.guardian.lower(),
            rec.actor.lower() if rec.actor else None,
            rec.domain_id,
            rec.uri,
            rec.registered_at,
            rec.retired_at,
            rec.proof_kind,
            rec.synced_block,
        )
        return AgentOnchainRecordRow(
            agent_id=row["agent_id"],
            chain_id=row["chain_id"],
            registry_address=row["registry_address"],
            pubkey=bytes(row["pubkey"]),
            guardian=row["guardian"],
            actor=row["actor"],
            domain_id=row["domain_id"],
            uri=row["uri"],
            registered_at=row["registered_at"],
            retired_at=row["retired_at"],
            proof_kind=row["proof_kind"],
            synced_block=row["synced_block"],
            synced_at=row["synced_at"],
        )


async def get_agent_onchain_record(
    pool: asyncpg.Pool, agent_id: str, chain_id: int
) -> AgentOnchainRecordRow | None:
    query = """
        SELECT agent_id, chain_id, registry_address, pubkey, guardian, actor,
               domain_id, uri, registered_at, retired_at, proof_kind, synced_block, synced_at
        FROM agent_onchain_records
        WHERE agent_id = $1 AND chain_id = $2
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(query, agent_id, chain_id)
        if not row:
            return None
        return AgentOnchainRecordRow(
            agent_id=row["agent_id"],
            chain_id=row["chain_id"],
            registry_address=row["registry_address"],
            pubkey=bytes(row["pubkey"]),
            guardian=row["guardian"],
            actor=row["actor"],
            domain_id=row["domain_id"],
            uri=row["uri"],
            registered_at=row["registered_at"],
            retired_at=row["retired_at"],
            proof_kind=row["proof_kind"],
            synced_block=row["synced_block"],
            synced_at=row["synced_at"],
        )


@dataclass
class OtelSpanRow:
    id: UUID
    agent_id: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: str
    start_time: datetime
    end_time: datetime
    status_code: str
    attributes: dict[str, Any]
    created_at: datetime


@dataclass
class OtelLogRow:
    event_name: str | None
    severity_text: str | None
    body: str | None
    attributes: dict[str, Any]
    trace_id: str | None
    span_id: str | None
    time: datetime


@dataclass
class RecentTraceRow:
    trace_id: str
    name: str
    start_time: datetime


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
    attributes: dict[str, Any],
    phi_flags: Sequence[str] | None = None,
) -> None:
    query = """
        INSERT INTO otel_spans
            (id, agent_id, trace_id, span_id, parent_span_id, name, kind, start_time, end_time, status_code, attributes, phi_flags)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb, $12)
    """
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
            json.dumps(attributes),
            list(phi_flags) if phi_flags is not None else None,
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
    attributes: dict[str, Any],
    start_time: datetime | None,
    time: datetime,
    evidence_tier: str,
    phi_flags: Sequence[str] | None = None,
) -> None:
    query = """
        INSERT INTO otel_metrics
            (id, agent_id, name, description, unit, data_type, temporality, value, attributes, start_time, time, evidence_tier, phi_flags)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10, $11, $12, $13)
    """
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
            json.dumps(attributes),
            start_time,
            time,
            evidence_tier,
            list(phi_flags) if phi_flags is not None else None,
        )


async def insert_otel_log(
    pool: asyncpg.Pool,
    id: UUID,
    agent_id: str,
    event_name: str | None,
    severity_text: str | None,
    severity_number: int | None,
    body: str | None,
    attributes: dict[str, Any],
    trace_id: str | None,
    span_id: str | None,
    time: datetime,
    evidence_tier: str,
    phi_flags: Sequence[str] | None = None,
) -> None:
    query = """
        INSERT INTO otel_logs
            (id, agent_id, event_name, severity_text, severity_number, body, attributes, trace_id, span_id, time, evidence_tier, phi_flags)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11, $12, $13)
    """
    async with pool.acquire() as conn:
        await conn.execute(
            query,
            id,
            agent_id,
            event_name,
            severity_text,
            severity_number,
            body,
            json.dumps(attributes),
            trace_id,
            span_id,
            time,
            evidence_tier,
            list(phi_flags) if phi_flags is not None else None,
        )


async def get_recent_root_spans(
    pool: asyncpg.Pool, agent_id: str, limit: int = 50
) -> list[RecentTraceRow]:
    query = """
        SELECT trace_id, name, start_time
        FROM otel_spans
        WHERE agent_id = $1 AND parent_span_id IS NULL
        ORDER BY start_time DESC
        LIMIT $2
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, agent_id, limit)
        return [
            RecentTraceRow(
                trace_id=r["trace_id"],
                name=r["name"],
                start_time=r["start_time"],
            )
            for r in rows
        ]


async def get_recent_spans_flat(
    pool: asyncpg.Pool, agent_id: str, limit: int = 50
) -> list[OtelSpanRow]:
    query = """
        SELECT id, agent_id, trace_id, span_id, parent_span_id, name, kind, start_time, end_time, status_code, attributes, created_at
        FROM otel_spans
        WHERE agent_id = $1
        ORDER BY start_time DESC
        LIMIT $2
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, agent_id, limit)
        return [
            OtelSpanRow(
                id=r["id"],
                agent_id=r["agent_id"],
                trace_id=r["trace_id"],
                span_id=r["span_id"],
                parent_span_id=r["parent_span_id"],
                name=r["name"],
                kind=r["kind"],
                start_time=r["start_time"],
                end_time=r["end_time"],
                status_code=r["status_code"],
                attributes=json.loads(r["attributes"]) if isinstance(r["attributes"], str) else dict(r["attributes"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]


async def get_otel_spans_for_trace(
    pool: asyncpg.Pool, trace_id: str
) -> list[OtelSpanRow]:
    query = """
        SELECT id, agent_id, trace_id, span_id, parent_span_id, name, kind, start_time, end_time, status_code, attributes, created_at
        FROM otel_spans
        WHERE trace_id = $1
        ORDER BY start_time ASC
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, trace_id)
        return [
            OtelSpanRow(
                id=r["id"],
                agent_id=r["agent_id"],
                trace_id=r["trace_id"],
                span_id=r["span_id"],
                parent_span_id=r["parent_span_id"],
                name=r["name"],
                kind=r["kind"],
                start_time=r["start_time"],
                end_time=r["end_time"],
                status_code=r["status_code"],
                attributes=json.loads(r["attributes"]) if isinstance(r["attributes"], str) else dict(r["attributes"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]


async def agent_token_usage(
    pool: asyncpg.Pool, agent_id: str, since: datetime
) -> list[tuple[str, float]]:
    query = """
        SELECT token_type, SUM(v) AS total FROM (
            SELECT COALESCE(attributes->>'type', 'unspecified') AS token_type, SUM(value) AS v
            FROM otel_metrics
            WHERE agent_id = $1 AND unit = 'tokens' AND time >= $2 AND temporality = 'delta'
            GROUP BY 1, attributes
            UNION ALL
            SELECT token_type, v FROM (
                SELECT DISTINCT ON (attributes)
                       COALESCE(attributes->>'type', 'unspecified') AS token_type, value AS v
                FROM otel_metrics
                WHERE agent_id = $1 AND unit = 'tokens' AND time >= $2 AND temporality <> 'delta'
                ORDER BY attributes, time DESC
            ) latest_per_series
        ) reduced
        GROUP BY 1
        ORDER BY 1
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, agent_id, since)
        return [(r["token_type"], float(r["total"] or 0.0)) for r in rows]


async def agent_cost_usage(
    pool: asyncpg.Pool, agent_id: str, since: datetime
) -> list[tuple[str, float]]:
    query = """
        SELECT model, SUM(v) AS total FROM (
            SELECT COALESCE(attributes->>'model', 'unspecified') AS model, SUM(value) AS v
            FROM otel_metrics
            WHERE agent_id = $1 AND unit = 'USD' AND time >= $2 AND temporality = 'delta'
            GROUP BY 1, attributes
            UNION ALL
            SELECT model, v FROM (
                SELECT DISTINCT ON (attributes)
                       COALESCE(attributes->>'model', 'unspecified') AS model, value AS v
                FROM otel_metrics
                WHERE agent_id = $1 AND unit = 'USD' AND time >= $2 AND temporality <> 'delta'
                ORDER BY attributes, time DESC
            ) latest_per_series
        ) reduced
        GROUP BY 1
        ORDER BY 2 DESC
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, agent_id, since)
        return [(r["model"], float(r["total"] or 0.0)) for r in rows]


async def recent_otel_logs(
    pool: asyncpg.Pool, agent_id: str, limit: int = 50
) -> list[OtelLogRow]:
    query = """
        SELECT event_name, severity_text, body, attributes, trace_id, span_id, time
        FROM otel_logs
        WHERE agent_id = $1
        ORDER BY time DESC
        LIMIT $2
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, agent_id, limit)
        return [
            OtelLogRow(
                event_name=r["event_name"],
                severity_text=r["severity_text"],
                body=r["body"],
                attributes=json.loads(r["attributes"]) if isinstance(r["attributes"], str) else dict(r["attributes"]),
                trace_id=r["trace_id"],
                span_id=r["span_id"],
                time=r["time"],
            )
            for r in rows
        ]


async def count_ais_axis_zeroes(
    pool: asyncpg.Pool, agent_id: str, since: datetime
) -> list[tuple[str, int]]:
    query = """
        SELECT COALESCE(attributes->>'axis', 'unknown') AS axis, COUNT(*) AS count
        FROM otel_logs
        WHERE agent_id = $1 AND event_name = 'ais.axis_zeroed' AND time >= $2
        GROUP BY COALESCE(attributes->>'axis', 'unknown') ORDER BY axis
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, agent_id, since)
        return [(r["axis"], int(r["count"])) for r in rows]


async def otel_volume_buckets(
    pool: asyncpg.Pool, agent_id: str, bucket_interval: str, since: datetime
) -> list[tuple[datetime, int]]:
    query = """
        SELECT
            time_bucket($1::interval, created_at) AS bucket_start,
            COUNT(*) AS span_count
        FROM otel_spans
        WHERE agent_id = $2 AND created_at >= $3
        GROUP BY bucket_start
        ORDER BY bucket_start ASC
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, bucket_interval, agent_id, since)
        return [(r["bucket_start"], int(r["span_count"])) for r in rows]


@dataclass(slots=True)
class LeaderboardCacheRow:
    agent_id: str
    sovereign_agent_address: str
    effective_score: str
    refreshed_at: datetime


@dataclass(slots=True)
class LeaderboardSyncRow:
    agent_count: int
    synced_at: datetime


async def get_leaderboard_sync_on_chain(
    pool: asyncpg.Pool,
    chain_id: int,
) -> LeaderboardSyncRow | None:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT agent_count, synced_at FROM leaderboard_sync WHERE chain_id = $1",
            chain_id,
        )
        if not row:
            return None
        return LeaderboardSyncRow(
            agent_count=row["agent_count"],
            synced_at=row["synced_at"],
        )


async def list_leaderboard_cache_on_chain(
    pool: asyncpg.Pool,
    chain_id: int,
) -> list[LeaderboardCacheRow]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT agent_id, sovereign_agent_address, effective_score, refreshed_at FROM leaderboard_cache WHERE chain_id = $1",
            chain_id,
        )
        return [
            LeaderboardCacheRow(
                agent_id=r["agent_id"],
                sovereign_agent_address=r["sovereign_agent_address"],
                effective_score=r["effective_score"],
                refreshed_at=r["refreshed_at"],
            )
            for r in rows
        ]


@dataclass(slots=True)
class TelemetryEventDetailRow:
    id: UUID
    agent_id: str
    nonce: int
    performance_variance: float
    hgi_raw: float
    gpu_hours_verified: float
    flagged: bool
    zk_verified: bool
    leaf_hash: bytes
    payload: dict[str, Any]
    merkle_root_id: UUID | None
    leaf_index: int | None
    created_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "agent_id": self.agent_id,
            "nonce": self.nonce,
            "performance_variance": self.performance_variance,
            "hgi_raw": self.hgi_raw,
            "gpu_hours_verified": self.gpu_hours_verified,
            "flagged": self.flagged,
            "zk_verified": self.zk_verified,
            "leaf_hash": self.leaf_hash.hex() if isinstance(self.leaf_hash, bytes) else str(self.leaf_hash),
            "payload": self.payload,
            "merkle_root_id": str(self.merkle_root_id) if self.merkle_root_id else None,
            "leaf_index": self.leaf_index,
            "created_at": self.created_at.isoformat() if hasattr(self.created_at, "isoformat") else str(self.created_at),
        }


async def get_recent_telemetry(
    pool: asyncpg.Pool,
    agent_id: str,
    limit: int = 50,
) -> list[TelemetryEventDetailRow]:
    query = """
        SELECT id, agent_id, nonce, performance_variance, hgi_raw, gpu_hours_verified,
               flagged, zk_verified, leaf_hash, payload, merkle_root_id, leaf_index, created_at
        FROM telemetry_events
        WHERE agent_id = $1
        ORDER BY created_at DESC
        LIMIT $2
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, agent_id, limit)
        results = []
        for r in rows:
            payload = r["payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            results.append(
                TelemetryEventDetailRow(
                    id=r["id"],
                    agent_id=r["agent_id"],
                    nonce=r["nonce"],
                    performance_variance=float(r["performance_variance"]),
                    hgi_raw=float(r["hgi_raw"]),
                    gpu_hours_verified=float(r["gpu_hours_verified"]),
                    flagged=bool(r["flagged"]),
                    zk_verified=bool(r["zk_verified"]),
                    leaf_hash=r["leaf_hash"],
                    payload=payload,
                    merkle_root_id=r["merkle_root_id"],
                    leaf_index=r["leaf_index"],
                    created_at=r["created_at"],
                )
            )
        return results


@dataclass(slots=True)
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "profile_id": self.profile_id,
            "agent_id": self.agent_id,
            "session_id": self.session_id,
            "root_hash": self.root_hash,
            "leaf_count": self.leaf_count,
            "idempotency_key": self.idempotency_key,
            "metadata": self.metadata,
            "anchored_at": self.anchored_at.isoformat() if hasattr(self.anchored_at, "isoformat") else str(self.anchored_at),
        }


async def upsert_memory_profile(pool: asyncpg.Pool, profile_id: str, agent_id: str) -> None:
    query = """
        INSERT INTO memory_profiles(profile_id, agent_id)
        VALUES($1, $2)
        ON CONFLICT(profile_id) DO UPDATE
        SET agent_id = EXCLUDED.agent_id
        WHERE memory_profiles.agent_id = EXCLUDED.agent_id
    """
    async with pool.acquire() as conn:
        await conn.execute(query, profile_id, agent_id)


async def get_memory_profile_agent(pool: asyncpg.Pool, profile_id: str) -> str | None:
    query = "SELECT agent_id FROM memory_profiles WHERE profile_id = $1"
    async with pool.acquire() as conn:
        return await conn.fetchval(query, profile_id)


async def insert_memory_anchor(
    pool: asyncpg.Pool,
    profile_id: str,
    agent_id: str,
    session_id: str,
    root_hash: str,
    leaf_count: int,
    idempotency_key: str,
    metadata: dict[str, Any],
) -> tuple[MemoryAnchorRow, bool]:
    check_query = """
        SELECT id, profile_id, agent_id, session_id, root_hash, leaf_count, idempotency_key, metadata, anchored_at
        FROM memory_anchors
        WHERE idempotency_key = $1 OR (profile_id = $2 AND session_id = $3)
    """
    insert_query = """
        INSERT INTO memory_anchors(profile_id, agent_id, session_id, root_hash, leaf_count, idempotency_key, metadata)
        VALUES($1, $2, $3, $4, $5, $6, $7)
        RETURNING id, profile_id, agent_id, session_id, root_hash, leaf_count, idempotency_key, metadata, anchored_at
    """
    meta_json = json.dumps(metadata)
    async with pool.acquire() as conn:
        existing = await conn.fetchrow(check_query, idempotency_key, profile_id, session_id)
        if existing:
            meta = existing["metadata"]
            if isinstance(meta, str):
                meta = json.loads(meta)
            row = MemoryAnchorRow(
                id=existing["id"],
                profile_id=existing["profile_id"],
                agent_id=existing["agent_id"],
                session_id=existing["session_id"],
                root_hash=existing["root_hash"],
                leaf_count=existing["leaf_count"],
                idempotency_key=existing["idempotency_key"],
                metadata=meta,
                anchored_at=existing["anchored_at"],
            )
            same = row.agent_id == agent_id and row.root_hash == root_hash and row.leaf_count == leaf_count
            return row, same

        row_raw = await conn.fetchrow(
            insert_query,
            profile_id,
            agent_id,
            session_id,
            root_hash,
            leaf_count,
            idempotency_key,
            meta_json,
        )
        meta = row_raw["metadata"]
        if isinstance(meta, str):
            meta = json.loads(meta)
        return (
            MemoryAnchorRow(
                id=row_raw["id"],
                profile_id=row_raw["profile_id"],
                agent_id=row_raw["agent_id"],
                session_id=row_raw["session_id"],
                root_hash=row_raw["root_hash"],
                leaf_count=row_raw["leaf_count"],
                idempotency_key=row_raw["idempotency_key"],
                metadata=meta,
                anchored_at=row_raw["anchored_at"],
            ),
            True,
        )


async def get_memory_anchors(
    pool: asyncpg.Pool,
    profile_id: str,
    limit: int = 50,
) -> list[MemoryAnchorRow]:
    query = """
        SELECT id, profile_id, agent_id, session_id, root_hash, leaf_count, idempotency_key, metadata, anchored_at
        FROM memory_anchors
        WHERE profile_id = $1
        ORDER BY anchored_at DESC
        LIMIT $2
    """
    clamped_limit = max(1, min(100, limit))
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, profile_id, clamped_limit)
        results = []
        for r in rows:
            meta = r["metadata"]
            if isinstance(meta, str):
                meta = json.loads(meta)
            results.append(
                MemoryAnchorRow(
                    id=r["id"],
                    profile_id=r["profile_id"],
                    agent_id=r["agent_id"],
                    session_id=r["session_id"],
                    root_hash=r["root_hash"],
                    leaf_count=r["leaf_count"],
                    idempotency_key=r["idempotency_key"],
                    metadata=meta,
                    anchored_at=r["anchored_at"],
                )
            )
        return results


@dataclass(slots=True)
class AuditEntryRow:
    id: UUID
    agent_id: str
    event_type: str
    decision: str
    metadata: dict[str, Any]
    created_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "agent_id": self.agent_id,
            "event_type": self.event_type,
            "decision": self.decision,
            "metadata": self.metadata,
            "created_at": self.created_at.isoformat() if hasattr(self.created_at, "isoformat") else str(self.created_at),
        }


async def insert_audit_entry(
    pool: asyncpg.Pool,
    agent_id: str,
    event_type: str,
    metadata: dict[str, Any],
    decision: str = "allow",
    intent_hash: str | None = None,
    invocation_id: str | None = None,
) -> str:
    query = """
        INSERT INTO audit_log (agent_id, event_type, decision, metadata, intent_type, created_at)
        VALUES ($1, $2, $3, $4, $5, NOW())
        RETURNING id
    """
    if intent_hash:
        metadata["intended_state_hash"] = intent_hash
    if invocation_id:
        metadata["invocation_id"] = invocation_id

    async with pool.acquire() as conn:
        row_id = await conn.fetchval(query, agent_id, event_type, decision, json.dumps(metadata), event_type)
        return str(row_id)


async def query_audit_entries(
    pool: asyncpg.Pool,
    agent_id: str | None = None,
    limit: int = 100,
) -> list[AuditEntryRow]:
    if agent_id:
        query = "SELECT id, agent_id, event_type, decision, metadata, created_at FROM audit_log WHERE agent_id = $1 ORDER BY created_at DESC LIMIT $2"
        async with pool.acquire() as conn:
            rows = await conn.fetch(query, agent_id, limit)
    else:
        query = "SELECT id, agent_id, event_type, decision, metadata, created_at FROM audit_log ORDER BY created_at DESC LIMIT $1"
        async with pool.acquire() as conn:
            rows = await conn.fetch(query, limit)

    results = []
    for r in rows:
        meta = r["metadata"]
        if isinstance(meta, str):
            meta = json.loads(meta)
        results.append(
            AuditEntryRow(
                id=r["id"],
                agent_id=r["agent_id"],
                event_type=r["event_type"],
                decision=r["decision"],
                metadata=meta,
                created_at=r["created_at"],
            )
        )
    return results


async def join_audit_invocation(
    pool: asyncpg.Pool,
    invocation_id: str,
) -> list[AuditEntryRow]:
    query = """
        SELECT id, agent_id, event_type, decision, metadata, created_at
        FROM audit_log
        WHERE metadata->>'invocation_id' = $1
        ORDER BY created_at ASC
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, invocation_id)
        results = []
        for r in rows:
            meta = r["metadata"]
            if isinstance(meta, str):
                meta = json.loads(meta)
            results.append(
                AuditEntryRow(
                    id=r["id"],
                    agent_id=r["agent_id"],
                    event_type=r["event_type"],
                    decision=r["decision"],
                    metadata=meta,
                    created_at=r["created_at"],
                )
            )
        return results


async def join_audit_intent(
    pool: asyncpg.Pool,
    intent_hash: str,
) -> list[AuditEntryRow]:
    query = """
        SELECT id, agent_id, event_type, decision, metadata, created_at
        FROM audit_log
        WHERE metadata->>'intended_state_hash' = $1
        ORDER BY created_at ASC
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, intent_hash)
        results = []
        for r in rows:
            meta = r["metadata"]
            if isinstance(meta, str):
                meta = json.loads(meta)
            results.append(
                AuditEntryRow(
                    id=r["id"],
                    agent_id=r["agent_id"],
                    event_type=r["event_type"],
                    decision=r["decision"],
                    metadata=meta,
                    created_at=r["created_at"],
                )
            )
        return results

    invocation_id: str | None
    intended_state_hash: str | None
    intent_type: str | None
    intent_at: datetime | None
    tool: str | None
    outcome: str | None
    outcome_at: datetime | None
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "invocation_id": self.invocation_id,
            "intended_state_hash": self.intended_state_hash,
            "intent_type": self.intent_type,
            "intent_at": self.intent_at.isoformat() if self.intent_at else None,
            "tool": self.tool,
            "outcome": self.outcome,
            "outcome_at": self.outcome_at.isoformat() if self.outcome_at else None,
            "status": self.status,
        }


async def reconcile_agent_intent_outcome(
    pool: asyncpg.Pool,
    agent_id: str,
    limit: int = 200,
) -> list[IntentOutcomeRow]:
    query = """
        WITH intent_rows AS (
            SELECT
                a.metadata->>'invocation_id' AS invocation_id,
                a.metadata->>'intended_state_hash' AS intended_state_hash,
                a.intent_type,
                a.created_at AS intent_at
            FROM audit_log a
            WHERE a.agent_id = $1
              AND a.decision = 'allow'
              AND a.metadata ? 'intended_state_hash'
        ),
        intents AS (
            SELECT *, CASE WHEN invocation_id IS NULL THEN 1
                           ELSE COUNT(*) OVER (PARTITION BY invocation_id) END AS invocation_count
            FROM intent_rows
        ),
        outcome_rows AS (
            SELECT
                a.metadata->>'invocation_id' AS invocation_id,
                a.metadata->>'intended_state_hash' AS intended_state_hash,
                NULL::text AS tool,
                a.decision AS outcome,
                a.created_at AS outcome_at
            FROM audit_log a
            WHERE a.agent_id = $1
              AND a.event_type = 'posttool_effect'
              AND a.metadata ? 'intended_state_hash'
            UNION ALL
            SELECT
                span->'metadata'->>'invocation_id' AS invocation_id,
                span->'metadata'->>'intended_state_hash' AS intended_state_hash,
                span->'metadata'->>'tool' AS tool,
                span->'metadata'->>'outcome' AS outcome,
                t.created_at AS outcome_at
            FROM telemetry_events t,
                 jsonb_array_elements(COALESCE(t.payload->'otel_spans', '[]'::jsonb)) AS span
            WHERE t.agent_id = $1
              AND span->'metadata'->>'event' = 'claude_tool_result'
              AND span->'metadata' ? 'intended_state_hash'
              AND NOT EXISTS (
                  SELECT 1
                  FROM audit_log authoritative
                  WHERE authoritative.agent_id = $1
                    AND authoritative.event_type = 'posttool_effect'
                    AND authoritative.metadata->>'invocation_id' = span->'metadata'->>'invocation_id'
              )
        ),
        outcomes AS (
            SELECT *, CASE WHEN invocation_id IS NULL THEN 1
                           ELSE COUNT(*) OVER (PARTITION BY invocation_id) END AS invocation_count
            FROM outcome_rows
        )
        SELECT
            COALESCE(i.invocation_id, o.invocation_id) AS invocation_id,
            COALESCE(i.intended_state_hash, o.intended_state_hash) AS intended_state_hash,
            i.intent_type,
            i.intent_at,
            o.tool,
            o.outcome,
            o.outcome_at,
            CASE
                WHEN COALESCE(i.invocation_id, o.invocation_id) IS NULL
                    THEN 'legacy_hash_only'
                WHEN COALESCE(i.invocation_count, 0) > 1 OR COALESCE(o.invocation_count, 0) > 1
                    THEN 'duplicate_invocation'
                WHEN i.intended_state_hash IS NOT NULL AND o.intended_state_hash IS NOT NULL
                     AND i.intended_state_hash <> o.intended_state_hash
                    THEN 'correlation_conflict'
                WHEN i.intended_state_hash IS NOT NULL AND o.intended_state_hash IS NOT NULL
                    THEN 'reconciled'
                WHEN i.intended_state_hash IS NOT NULL
                    THEN 'intent_without_outcome'
                ELSE 'outcome_without_intent'
            END AS status
        FROM intents i
        FULL OUTER JOIN outcomes o
          ON o.invocation_id IS NOT NULL
         AND i.invocation_id IS NOT NULL
         AND o.invocation_id = i.invocation_id
        ORDER BY COALESCE(o.outcome_at, i.intent_at) DESC
        LIMIT $2
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, agent_id, limit)
        return [
            IntentOutcomeRow(
                invocation_id=r["invocation_id"],
                intended_state_hash=r["intended_state_hash"],
                intent_type=r["intent_type"],
                intent_at=r["intent_at"],
                tool=r["tool"],
                outcome=r["outcome"],
                outcome_at=r["outcome_at"],
                status=r["status"],
            )
            for r in rows
        ]

    bucket_start: datetime
    event_count: int
    compliance_observed_count: int
    sacrifice_observed_count: int


async def ais_history_buckets(
    pool: asyncpg.Pool,
    agent_id: str,
    bucket_interval: str,
    since: datetime,
) -> list[AisHistoryBucket]:
    query = """
        SELECT
            time_bucket($1::interval, timestamp) AS bucket_start,
            COUNT(*) AS event_count,
            COUNT(*) FILTER (WHERE compliance IS NOT NULL) AS compliance_observed_count,
            COUNT(*) FILTER (WHERE sacrifice IS NOT NULL) AS sacrifice_observed_count
        FROM telemetry_events
        WHERE agent_id = $2 AND timestamp >= $3
        GROUP BY bucket_start
        ORDER BY bucket_start ASC
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(query, bucket_interval, agent_id, since)
        return [
            AisHistoryBucket(
                bucket_start=r["bucket_start"],
                event_count=int(r["event_count"]),
                compliance_observed_count=int(r["compliance_observed_count"]),
                sacrifice_observed_count=int(r["sacrifice_observed_count"]),
            )
            for r in rows
        ]


@dataclass
class Erc8004BindingRow:
    agent_id: str
    chain_id: int
    identity_registry_address: str
    agent_token_id: str
    registration_uri: str
    registration_sha256: str
    nft_owner_address: str
    agent_wallet_address: str | None
    binding_status: str
    verified_at: datetime
    last_checked_at: datetime


async def get_erc8004_binding(
    pool: asyncpg.Pool,
    agent_id: str,
) -> Erc8004BindingRow | None:
    query = """
        SELECT agent_id, chain_id, identity_registry_address, agent_token_id,
               registration_uri, registration_sha256, nft_owner_address,
               agent_wallet_address, binding_status, verified_at, last_checked_at
        FROM erc8004_identity_bindings
        WHERE agent_id = $1
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(query, agent_id)
        if not row:
            return None
        return Erc8004BindingRow(
            agent_id=row["agent_id"],
            chain_id=int(row["chain_id"]),
            identity_registry_address=row["identity_registry_address"],
            agent_token_id=str(row["agent_token_id"]),
            registration_uri=row["registration_uri"],
            registration_sha256=row["registration_sha256"],
            nft_owner_address=row["nft_owner_address"],
            agent_wallet_address=row["agent_wallet_address"],
            binding_status=row["binding_status"],
            verified_at=row["verified_at"],
            last_checked_at=row["last_checked_at"],
        )


async def list_erc8004_binding_statuses(pool: asyncpg.Pool) -> dict[str, str]:
    query = "SELECT agent_id, binding_status FROM erc8004_identity_bindings"
    async with pool.acquire() as conn:
        rows = await conn.fetch(query)
        return {str(r["agent_id"]): str(r["binding_status"]) for r in rows}


async def upsert_erc8004_binding(
    pool: asyncpg.Pool,
    *,
    agent_id: str,
    chain_id: int,
    identity_registry_address: str,
    agent_token_id: str,
    registration_uri: str,
    registration_sha256: str,
    nft_owner_address: str,
    agent_wallet_address: str | None,
    binding_status: str = "verified",
    verified_at: datetime | None = None,
) -> Erc8004BindingRow:
    ts = verified_at or datetime.now(timezone.utc)
    query = """
        INSERT INTO erc8004_identity_bindings (
            agent_id, chain_id, identity_registry_address, agent_token_id,
            registration_uri, registration_sha256, nft_owner_address,
            agent_wallet_address, binding_status, verified_at, last_checked_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $10)
        ON CONFLICT (agent_id) DO UPDATE SET
            chain_id = EXCLUDED.chain_id,
            identity_registry_address = EXCLUDED.identity_registry_address,
            agent_token_id = EXCLUDED.agent_token_id,
            registration_uri = EXCLUDED.registration_uri,
            registration_sha256 = EXCLUDED.registration_sha256,
            nft_owner_address = EXCLUDED.nft_owner_address,
            agent_wallet_address = EXCLUDED.agent_wallet_address,
            binding_status = EXCLUDED.binding_status,
            verified_at = EXCLUDED.verified_at,
            last_checked_at = EXCLUDED.last_checked_at
        RETURNING agent_id, chain_id, identity_registry_address, agent_token_id,
                  registration_uri, registration_sha256, nft_owner_address,
                  agent_wallet_address, binding_status, verified_at, last_checked_at
    """
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            query,
            agent_id,
            int(chain_id),
            identity_registry_address,
            str(agent_token_id),
            registration_uri,
            registration_sha256,
            nft_owner_address,
            agent_wallet_address,
            binding_status,
            ts,
        )
        return Erc8004BindingRow(
            agent_id=row["agent_id"],
            chain_id=int(row["chain_id"]),
            identity_registry_address=row["identity_registry_address"],
            agent_token_id=str(row["agent_token_id"]),
            registration_uri=row["registration_uri"],
            registration_sha256=row["registration_sha256"],
            nft_owner_address=row["nft_owner_address"],
            agent_wallet_address=row["agent_wallet_address"],
            binding_status=row["binding_status"],
            verified_at=row["verified_at"],
            last_checked_at=row["last_checked_at"],
        )


