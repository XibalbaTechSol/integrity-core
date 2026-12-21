"""Persistence for identity v2 subjects and challenge nonces.

Two implementations, one interface: Postgres for the service, in-memory for tests.
The in-memory one is not a deployment option — it has no cross-process atomicity, so
two Oracle instances behind a load balancer would each happily accept the same nonce
twice. That is stated here rather than discovered in production.
"""
from __future__ import annotations

import json
import secrets
import time
from typing import Any, Protocol

import asyncpg


class SubjectStore(Protocol):
    async def get(self, subject: str) -> dict[str, Any] | None: ...
    async def insert(self, record: dict[str, Any]) -> bool: ...
    async def replace(self, record: dict[str, Any], *, expected_version: int) -> bool: ...
    async def issue_nonce(self, *, nonce: str, subject: str | None, audience: str, expires_at: int) -> None: ...
    async def consume_nonce(self, *, nonce: str, subject: str | None, audience: str) -> bool: ...


def _decode_document(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return json.loads(value)
    return value


class PostgresSubjectStore:
    """Subject rows in Postgres. Nonce consumption is a single atomic DELETE."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def get(self, subject: str) -> dict[str, Any] | None:
        row = await self._pool.fetchrow(
            "SELECT subject, document, version, guardian, memory_root, memory_epoch, tenant_id "
            "FROM subjects WHERE subject = $1",
            subject,
        )
        if row is None:
            return None
        return {
            "subject": row["subject"],
            "document": _decode_document(row["document"]),
            "version": int(row["version"]),
            "guardian": row["guardian"],
            "memory_root": row["memory_root"],
            "memory_epoch": int(row["memory_epoch"]),
            "tenant_id": row["tenant_id"],
        }

    async def insert(self, record: dict[str, Any]) -> bool:
        result = await self._pool.execute(
            "INSERT INTO subjects "
            "(subject, document, version, guardian, memory_root, memory_epoch, tenant_id) "
            "VALUES ($1, $2::jsonb, $3, $4, $5, $6, $7) ON CONFLICT (subject) DO NOTHING",
            record["subject"],
            json.dumps(record["document"]),
            int(record["version"]),
            record.get("guardian"),
            record["memory_root"],
            int(record["memory_epoch"]),
            record.get("tenant_id"),
        )
        return str(result).startswith("INSERT 0 1")

    async def replace(self, record: dict[str, Any], *, expected_version: int) -> bool:
        result = await self._pool.execute(
            "UPDATE subjects SET document = $2::jsonb, version = $3, guardian = $4, "
            "memory_root = $5, memory_epoch = $6, tenant_id = $8, updated_at = now() "
            "WHERE subject = $1 AND version = $7",
            record["subject"],
            json.dumps(record["document"]),
            int(record["version"]),
            record.get("guardian"),
            record["memory_root"],
            int(record["memory_epoch"]),
            int(expected_version),
            record.get("tenant_id"),
        )
        return str(result).startswith("UPDATE 1")

    async def issue_nonce(self, *, nonce: str, subject: str | None, audience: str, expires_at: int) -> None:
        await self._pool.execute(
            "INSERT INTO subject_nonces (nonce, subject, audience, expires_at) "
            "VALUES ($1, $2, $3, to_timestamp($4))",
            nonce,
            subject,
            audience,
            int(expires_at),
        )

    async def consume_nonce(self, *, nonce: str, subject: str | None, audience: str) -> bool:
        # Atomic single-use: the DELETE is the reservation. Two concurrent callers cannot
        # both see a row, and an unknown nonce returns no row at all.
        result = await self._pool.execute(
            "DELETE FROM subject_nonces WHERE nonce = $1 AND audience = $2 "
            "AND ($3::text IS NULL OR subject IS NULL OR subject = $3::text) "
            "AND expires_at > now()",
            nonce,
            audience,
            subject,
        )
        return str(result).startswith("DELETE 1")


class InMemorySubjectStore:
    """Single-process store for tests and local development only."""

    def __init__(self, *, clock: Any = time.time) -> None:
        self._subjects: dict[str, dict[str, Any]] = {}
        self._nonces: dict[str, dict[str, Any]] = {}
        self._clock = clock

    async def get(self, subject: str) -> dict[str, Any] | None:
        record = self._subjects.get(subject)
        return None if record is None else json.loads(json.dumps(record))

    async def insert(self, record: dict[str, Any]) -> bool:
        if record["subject"] in self._subjects:
            return False
        self._subjects[record["subject"]] = json.loads(json.dumps(record))
        return True

    async def replace(self, record: dict[str, Any], *, expected_version: int) -> bool:
        current = self._subjects.get(record["subject"])
        if current is None or int(current["version"]) != int(expected_version):
            return False
        self._subjects[record["subject"]] = json.loads(json.dumps(record))
        return True

    async def issue_nonce(self, *, nonce: str, subject: str | None, audience: str, expires_at: int) -> None:
        self._nonces[nonce] = {"subject": subject, "audience": audience, "expires_at": int(expires_at)}

    async def consume_nonce(self, *, nonce: str, subject: str | None, audience: str) -> bool:
        entry = self._nonces.get(nonce)
        if entry is None:
            return False
        if entry["audience"] != audience:
            return False
        if entry["expires_at"] <= int(self._clock()):
            del self._nonces[nonce]
            return False
        if entry["subject"] is not None and subject is not None and entry["subject"] != subject:
            return False
        del self._nonces[nonce]
        return True


def new_nonce() -> str:
    return secrets.token_urlsafe(32)
