"""
Durable local spool for audit-report deliveries the oracle failed to accept.

`app/audit.py`'s `report_decision`/`report_anchor_events` are best-effort HTTP
POSTs to the oracle -- by design, a failure there must never block or slow
down the caller's response (see audit.py's own module docstring). Before this
module, a failed POST was silently and permanently lost: logged once, then
gone. `docs/PRODUCTION_READINESS_PLAN.md`'s Workstream D names this gap
directly -- "a durable local export/spool queue in bcc_middleware so an
oracle outage cannot silently drop an audit report."

Closed with the simplest thing that is actually durable across a process
restart: one local SQLite file. This is a deliberate exception to this
service's usual "state is in-memory, single-process" posture
(`nonce_store.py`/`circuit_breaker.py`/`scoring_loop.py`'s dispute cooldown
all accept losing state on restart as fine) -- losing state on restart is
exactly the problem an audit trail cannot accept. A row is enqueued only
when the oracle POST itself fails; a successful POST never touches this file
-- the spool exists for the exception path, not the steady state.

Retry is a periodic background loop (`app/main.py`, mirroring
`scoring_loop.py`'s own periodic-cycle pattern: a pure, synchronous
`run_retry_cycle` here, wrapped in an asyncio loop there), with capped
exponential backoff per row so a prolonged outage doesn't turn into a retry
storm the moment the oracle comes back.

**Disclosed scope limitation, same axis as `nonce_store.py`/
`circuit_breaker.py`:** a single SQLite file is single-process/single-replica.
A multi-replica deployment needs a shared durable queue (e.g. the Redis
already present in the broader docker-compose topology), not N independent
local spools each retrying the same undelivered rows.

**Bounded:** the spool holds at most `settings.spool_max_rows` undelivered
rows. Rows already queued are retried indefinitely with a capped backoff and
are never deleted by the cap. At the cap, a *new* report is refused instead
(drop-newest) and counted in `spool_metrics.dropped_total`, with a throttled
warning log -- explicit, counted backpressure rather than silent loss or an
unbounded file. No dead-letter view exists yet; `status()` exposes pending
count, oldest-pending age, the cap and the drop counter.

**Backend selection (`settings.spool_backend`):** `"sqlite"` (default) is the
local file above. `"mongodb"` stores the same rows in MongoDB Atlas
(`BCC_SPOOL_MONGODB_URI`/`BCC_SPOOL_MONGODB_DB`), so the spool survives
container/host loss -- e.g. Render's free tier, where the local filesystem
(and thus a SQLite spool) is wiped on every spin-down/restart/redeploy. The
MongoDB backend removes the single-process/file limitation but adds a
duplicate-delivery risk if two processes run retry cycles concurrently
against the same database; delivery itself is unchanged (POST to Oracle,
delete on ack, receipt kept).
"""

from __future__ import annotations

import json
import logging
import hashlib
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.config import Settings

logger = logging.getLogger("bcc_middleware.spool")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS spool (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    endpoint_path TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    next_retry_at REAL NOT NULL,
    last_error TEXT
)
;
CREATE TABLE IF NOT EXISTS delivery_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    spool_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    oracle_ack TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    delivered_at REAL NOT NULL
)
;
CREATE TABLE IF NOT EXISTS spool_metrics (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
)
"""

# Throttle for the at-capacity warning: during a sustained outage every report
# is refused, so log at most once a minute (the counter still records each drop).
_DROP_WARN_INTERVAL_SECONDS = 60.0
_last_drop_warning = 0.0

# COUNT(*) on a large spool costs ~70 ms (measured on 300k rows), too much for
# every enqueue during an outage. Re-count at most every few seconds per DB file
# and track our own inserts in between; the cap may overshoot by at most one
# refresh window of inserts, negligible against spool_max_rows.
_COUNT_REFRESH_SECONDS = 10.0
_pending_cache: dict[str, tuple[int, float]] = {}


def _pending_estimate(conn: sqlite3.Connection, db_path: str, now: float) -> int:
    cached = _pending_cache.get(db_path)
    if cached is None or now - cached[1] >= _COUNT_REFRESH_SECONDS:
        count = conn.execute("SELECT COUNT(*) FROM spool").fetchone()[0]
        _pending_cache[db_path] = (count, now)
        return count
    return cached[0]


def _connect(settings: Settings) -> sqlite3.Connection:
    path = Path(settings.spool_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.executescript(_SCHEMA)
    conn.commit()
    return conn


def _enqueue_sqlite(settings: Settings, *, kind: str, endpoint_path: str, payload: dict, error: str) -> None:
    """Called from `audit.py` only after the live oracle POST already failed.

    Best-effort itself: if even writing to the local spool file fails (disk
    full, permissions), the original audit record is lost with a logged
    error -- there is no second fallback beyond local disk."""
    global _last_drop_warning
    try:
        conn = _connect(settings)
        try:
            now = time.time()
            pending = _pending_estimate(conn, settings.spool_db_path, now)
            if pending >= settings.spool_max_rows:
                conn.execute(
                    "INSERT INTO spool_metrics (name, value) VALUES ('dropped_total', 1) "
                    "ON CONFLICT(name) DO UPDATE SET value = value + 1"
                )
                conn.commit()
                if now - _last_drop_warning >= _DROP_WARN_INTERVAL_SECONDS:
                    _last_drop_warning = now
                    dropped = conn.execute("SELECT value FROM spool_metrics WHERE name = 'dropped_total'").fetchone()[0]
                    logger.warning(
                        "audit spool at capacity (%d rows, max %d) -- refusing new %s report; dropped_total=%d",
                        pending, settings.spool_max_rows, kind, dropped,
                    )
                return
            conn.execute(
                "INSERT INTO spool (kind, endpoint_path, payload_json, attempts, created_at, next_retry_at, last_error) "
                "VALUES (?, ?, ?, 0, ?, ?, ?)",
                (kind, endpoint_path, json.dumps(payload), now, now, error),
            )
            conn.commit()
            count, checked_at = _pending_cache.get(settings.spool_db_path, (pending, now))
            _pending_cache[settings.spool_db_path] = (count + 1, checked_at)
        finally:
            conn.close()
    except Exception:
        logger.exception("failed to spool undelivered audit report (kind=%s) -- record is lost", kind)


@dataclass
class RetryCycleResult:
    attempted: int
    delivered: int
    still_pending: int


def _payload_sha256(payload_json: str) -> str:
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


def _oracle_ack(resp: httpx.Response, endpoint_path: str) -> str:
    """Return a durable, non-secret acknowledgment value from Oracle."""
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if endpoint_path == "/v1/audit/ingest":
        value = body.get("id") if isinstance(body, dict) else None
        if not value:
            raise RuntimeError("Oracle audit acknowledgment did not include an id")
        return str(value)
    if endpoint_path == "/v1/audit/anchor":
        value = body.get("recorded") if isinstance(body, dict) else None
        if value is None:
            raise RuntimeError("Oracle anchor acknowledgment did not include recorded")
        return f"recorded:{value}"
    return "http:200"


def _backoff_seconds(settings: Settings, attempts: int) -> float:
    return min(settings.spool_max_backoff_seconds, settings.spool_retry_interval_seconds * (2**attempts))


def _run_retry_cycle_sqlite(settings: Settings, *, now: float | None = None) -> RetryCycleResult:
    """Retry one bounded batch of due rows: POST each again, delete it on
    success, and bump `attempts`/reschedule it on failure.

    Pure w.r.t. any event loop -- no asyncio here, matching
    `scoring_loop.run_sync_cycle`'s own separation. `app/main.py` wraps this
    in a periodic asyncio task the same way it wraps that function."""
    if now is None:
        now = time.time()
    conn = _connect(settings)
    try:
        rows = conn.execute(
            "SELECT id, endpoint_path, payload_json, attempts FROM spool "
            "WHERE next_retry_at <= ? ORDER BY id LIMIT ?",
            (now, settings.spool_retry_batch_size),
        ).fetchall()
        delivered = 0
        for row_id, endpoint_path, payload_json, attempts in rows:
            try:
                resp = httpx.post(
                    f"{settings.oracle_url.rstrip('/')}{endpoint_path}",
                    json=json.loads(payload_json),
                    trust_env=False,
            timeout=3.0,
                )
                resp.raise_for_status()
                oracle_ack = _oracle_ack(resp, endpoint_path)
            except Exception as exc:
                next_attempts = attempts + 1
                conn.execute(
                    "UPDATE spool SET attempts = ?, next_retry_at = ?, last_error = ? WHERE id = ?",
                    (next_attempts, now + _backoff_seconds(settings, next_attempts), str(exc), row_id),
                )
                logger.warning(
                    "spool retry failed for row %d (kind via %s), attempt %d, next retry in %.0fs: %s",
                    row_id,
                    endpoint_path,
                    next_attempts,
                    _backoff_seconds(settings, next_attempts),
                    exc,
                )
            else:
                conn.execute(
                    "INSERT INTO delivery_receipts "
                    "(spool_id, kind, oracle_ack, payload_sha256, delivered_at) "
                    "SELECT id, kind, ?, ?, ? FROM spool WHERE id = ?",
                    (oracle_ack, _payload_sha256(payload_json), now, row_id),
                )
                conn.execute("DELETE FROM spool WHERE id = ?", (row_id,))
                delivered += 1
        conn.commit()
        still_pending = conn.execute("SELECT COUNT(*) FROM spool").fetchone()[0]
    finally:
        conn.close()
    if delivered:
        # Deliveries delete rows; force the next enqueue to re-count rather than
        # refuse reports against a stale, too-high cached count.
        _pending_cache.pop(settings.spool_db_path, None)
    return RetryCycleResult(attempted=len(rows), delivered=delivered, still_pending=still_pending)


@dataclass
class SpoolStatus:
    pending: int
    oldest_pending_age_seconds: float | None
    max_rows: int = 0
    dropped_total: int = 0


def _status_sqlite(settings: Settings) -> SpoolStatus:
    """Read-only snapshot for an ops/health endpoint -- see `main.py`'s
    `GET /v1/audit/spool/status`."""
    conn = _connect(settings)
    try:
        pending = conn.execute("SELECT COUNT(*) FROM spool").fetchone()[0]
        oldest = conn.execute("SELECT MIN(created_at) FROM spool").fetchone()[0]
        row = conn.execute("SELECT value FROM spool_metrics WHERE name = 'dropped_total'").fetchone()
    finally:
        conn.close()
    age = (time.time() - oldest) if oldest is not None else None
    return SpoolStatus(
        pending=pending,
        oldest_pending_age_seconds=age,
        max_rows=settings.spool_max_rows,
        dropped_total=row[0] if row else 0,
    )


def _recent_receipts_sqlite(settings: Settings, *, limit: int = 20) -> list[dict]:
    """Return non-sensitive delivery receipts for operator attribution."""
    conn = _connect(settings)
    try:
        rows = conn.execute(
            "SELECT spool_id, kind, oracle_ack, payload_sha256, delivered_at "
            "FROM delivery_receipts ORDER BY id DESC LIMIT ?",
            (max(1, min(limit, 100)),),
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "spool_id": row[0],
            "kind": row[1],
            "oracle_ack": row[2],
            "payload_sha256": row[3],
            "delivered_at": row[4],
        }
        for row in rows
    ]


# --- MongoDB backend (Atlas) -------------------------------------------------
# Same queue semantics as the SQLite backend above, stored in MongoDB so the
# spool survives ephemeral-container hosts. Collection names mirror the
# SQLite tables: audit_spool / delivery_receipts / spool_metrics.

_MONGO_SPOOL_COLLECTION = "audit_spool"
_MONGO_RECEIPTS_COLLECTION = "delivery_receipts"
_MONGO_METRICS_COLLECTION = "spool_metrics"
_mongo_clients: dict[str, object] = {}


def _mongo_db(settings: Settings):
    """Cached MongoClient per URI; creates the retry-index once per client."""
    from pymongo import MongoClient

    uri = settings.spool_mongodb_uri
    client = _mongo_clients.get(uri)
    if client is None:
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        client[settings.spool_mongodb_db][_MONGO_SPOOL_COLLECTION].create_index("next_retry_at")
        _mongo_clients[uri] = client
    return client[settings.spool_mongodb_db]


def _enqueue_mongodb(
    settings: Settings, *, kind: str, endpoint_path: str, payload: dict, error: str
) -> None:
    """MongoDB mirror of `_enqueue_sqlite` (best-effort, same drop-newest cap)."""
    global _last_drop_warning
    try:
        db = _mongo_db(settings)
        coll = db[_MONGO_SPOOL_COLLECTION]
        now = time.time()
        pending = coll.count_documents({})
        if pending >= settings.spool_max_rows:
            metrics = db[_MONGO_METRICS_COLLECTION]
            metrics.update_one({"_id": "dropped_total"}, {"$inc": {"value": 1}}, upsert=True)
            if now - _last_drop_warning >= _DROP_WARN_INTERVAL_SECONDS:
                _last_drop_warning = now
                dropped = (metrics.find_one({"_id": "dropped_total"}) or {}).get("value", 0)
                logger.warning(
                    "audit spool at capacity (%d rows, max %d) -- refusing new %s report; dropped_total=%d",
                    pending,
                    settings.spool_max_rows,
                    kind,
                    dropped,
                )
            return
        coll.insert_one(
            {
                "kind": kind,
                "endpoint_path": endpoint_path,
                "payload_json": json.dumps(payload),
                "attempts": 0,
                "created_at": now,
                "next_retry_at": now,
                "last_error": error,
            }
        )
    except Exception:
        logger.exception("failed to spool undelivered audit report (kind=%s) -- record is lost", kind)


def _attempt_delivery(settings: Settings, endpoint_path: str, payload_json: str) -> str:
    resp = httpx.post(
        f"{settings.oracle_url.rstrip('/')}{endpoint_path}",
        json=json.loads(payload_json),
        trust_env=False,
        timeout=3.0,
    )
    resp.raise_for_status()
    return _oracle_ack(resp, endpoint_path)


def _run_retry_cycle_mongodb(
    settings: Settings, *, now: float | None = None
) -> RetryCycleResult:
    if now is None:
        now = time.time()
    db = _mongo_db(settings)
    coll = db[_MONGO_SPOOL_COLLECTION]
    rows = list(
        coll.find({"next_retry_at": {"$lte": now}})
        .sort([("_id", 1)])
        .limit(settings.spool_retry_batch_size)
    )
    delivered = 0
    for row in rows:
        try:
            oracle_ack = _attempt_delivery(settings, row["endpoint_path"], row["payload_json"])
        except Exception as exc:
            next_attempts = int(row.get("attempts", 0)) + 1
            next_retry_at = now + _backoff_seconds(settings, next_attempts)
            coll.update_one(
                {"_id": row["_id"]},
                {
                    "$set": {
                        "attempts": next_attempts,
                        "next_retry_at": next_retry_at,
                        "last_error": str(exc),
                    }
                },
            )
            logger.warning(
                "spool retry failed for row %s (kind via %s), attempt %d, next retry in %.0fs: %s",
                row["_id"],
                row["endpoint_path"],
                next_attempts,
                _backoff_seconds(settings, next_attempts),
                exc,
            )
        else:
            db[_MONGO_RECEIPTS_COLLECTION].insert_one(
                {
                    "spool_id": str(row["_id"]),
                    "kind": row["kind"],
                    "oracle_ack": oracle_ack,
                    "payload_sha256": _payload_sha256(row["payload_json"]),
                    "delivered_at": now,
                }
            )
            coll.delete_one({"_id": row["_id"]})
            delivered += 1
    return RetryCycleResult(
        attempted=len(rows),
        delivered=delivered,
        still_pending=coll.count_documents({}),
    )


def _status_mongodb(settings: Settings) -> SpoolStatus:
    db = _mongo_db(settings)
    pending = db[_MONGO_SPOOL_COLLECTION].count_documents({})
    oldest_doc = db[_MONGO_SPOOL_COLLECTION].find_one({}, sort=[("created_at", 1)])
    dropped_row = db[_MONGO_METRICS_COLLECTION].find_one({"_id": "dropped_total"})
    oldest = oldest_doc.get("created_at") if oldest_doc else None
    age = (time.time() - oldest) if oldest is not None else None
    return SpoolStatus(
        pending=pending,
        oldest_pending_age_seconds=age,
        max_rows=settings.spool_max_rows,
        dropped_total=int(dropped_row.get("value", 0)) if dropped_row else 0,
    )


def _recent_receipts_mongodb(settings: Settings, *, limit: int = 20) -> list[dict]:
    db = _mongo_db(settings)
    rows = db[_MONGO_RECEIPTS_COLLECTION].find().sort([("_id", -1)]).limit(max(1, min(limit, 100)))
    return [
        {
            "spool_id": str(row.get("spool_id", "")),
            "kind": row.get("kind", ""),
            "oracle_ack": row.get("oracle_ack", ""),
            "payload_sha256": row.get("payload_sha256", ""),
            "delivered_at": row.get("delivered_at"),
        }
        for row in rows
    ]


# --- Public dispatchers (backend selected by settings.spool_backend) --------


def enqueue(settings: Settings, *, kind: str, endpoint_path: str, payload: dict, error: str) -> None:
    if settings.spool_backend == "mongodb":
        _enqueue_mongodb(settings, kind=kind, endpoint_path=endpoint_path, payload=payload, error=error)
    else:
        _enqueue_sqlite(settings, kind=kind, endpoint_path=endpoint_path, payload=payload, error=error)


def run_retry_cycle(settings: Settings, *, now: float | None = None) -> RetryCycleResult:
    if settings.spool_backend == "mongodb":
        return _run_retry_cycle_mongodb(settings, now=now)
    return _run_retry_cycle_sqlite(settings, now=now)


def status(settings: Settings) -> SpoolStatus:
    if settings.spool_backend == "mongodb":
        return _status_mongodb(settings)
    return _status_sqlite(settings)


def recent_receipts(settings: Settings, *, limit: int = 20) -> list[dict]:
    if settings.spool_backend == "mongodb":
        return _recent_receipts_mongodb(settings, limit=limit)
    return _recent_receipts_sqlite(settings, limit=limit)
