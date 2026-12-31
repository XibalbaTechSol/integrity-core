"""
Tests for the MongoDB-backed audit spool (`app/spool.py` with
`spool_backend="mongodb"`): same queue semantics as the SQLite backend in
test_spool.py, against a tiny in-memory fake implementing only the pymongo
surface app/spool.py uses. The fake stands in for Atlas so the suite needs
no live MongoDB; durability across container loss is the backend's raison
d'etre (Render free tier wipes local files on spin-down/restart/redeploy).
"""

import pytest
import respx
from httpx import Response

from app import spool as spool_module
from app.config import Settings
from app.spool import enqueue, recent_receipts, run_retry_cycle, status

_ORACLE_URL = "http://oracle.test"


class _FakeCursor(list):
    def sort(self, keys, direction=1):
        if isinstance(keys, str):
            keys = [(keys, direction)]
        for field, dir_ in reversed(list(keys)):
            list.sort(self, key=lambda d, f=field: d.get(f), reverse=dir_ < 0)
        return self

    def limit(self, n):
        return _FakeCursor(self[:n])


class _FakeResult:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _FakeCollection:
    def __init__(self):
        self.docs: list[dict] = []
        self._next_id = 1

    @staticmethod
    def _matches(doc, filt):
        for key, expected in (filt or {}).items():
            if isinstance(expected, dict):
                for op, operand in expected.items():
                    if op == "$lte" and not (doc.get(key) is not None and doc[key] <= operand):
                        return False
                    if op == "$gte" and not (doc.get(key) is not None and doc[key] >= operand):
                        return False
            elif doc.get(key) != expected:
                return False
        return True

    def create_index(self, *args, **kwargs):
        return "fake-index"

    def insert_one(self, doc):
        stored = dict(doc)
        stored.setdefault("_id", self._next_id)
        self._next_id += 1
        self.docs.append(stored)
        return _FakeResult(inserted_id=stored["_id"])

    def find(self, filt=None):
        return _FakeCursor([dict(d) for d in self.docs if self._matches(d, filt)])

    def find_one(self, filt=None, sort=None):
        rows = [d for d in self.docs if self._matches(d, filt)]
        if not rows:
            return None
        if sort:
            for field, dir_ in reversed(list(sort)):
                rows.sort(key=lambda d, f=field: d.get(f), reverse=dir_ < 0)
        return dict(rows[0])

    def update_one(self, filt, update, upsert=False):
        for doc in self.docs:
            if self._matches(doc, filt):
                for key, value in update.get("$set", {}).items():
                    doc[key] = value
                for key, value in update.get("$inc", {}).items():
                    doc[key] = doc.get(key, 0) + value
                return _FakeResult(matched_count=1, modified_count=1)
        if upsert:
            doc = {k: v for k, v in (filt or {}).items() if not isinstance(v, dict)}
            for key, value in update.get("$set", {}).items():
                doc[key] = value
            for key, value in update.get("$inc", {}).items():
                doc[key] = doc.get(key, 0) + value
            self.docs.append(doc)
            return _FakeResult(matched_count=0, modified_count=0)
        return _FakeResult(matched_count=0, modified_count=0)

    def delete_one(self, filt):
        for index, doc in enumerate(self.docs):
            if self._matches(doc, filt):
                del self.docs[index]
                return _FakeResult(deleted_count=1)
        return _FakeResult(deleted_count=0)

    def count_documents(self, filt=None):
        return sum(1 for d in self.docs if self._matches(d, filt))


class _FakeDB:
    def __init__(self):
        self._cols: dict[str, _FakeCollection] = {}

    def __getitem__(self, name):
        return self._cols.setdefault(name, _FakeCollection())


@pytest.fixture
def mongo_db(monkeypatch):
    db = _FakeDB()
    monkeypatch.setattr(spool_module, "_mongo_db", lambda settings: db)
    return db


def _settings(**overrides) -> Settings:
    kwargs = dict(
        oracle_url=_ORACLE_URL,
        spool_backend="mongodb",
        spool_mongodb_uri="mongodb://fake.invalid",
        spool_retry_interval_seconds=1,
        spool_max_backoff_seconds=60,
    )
    kwargs.update(overrides)
    return Settings(**kwargs)


def test_enqueue_then_status_reports_pending(mongo_db):
    settings = _settings()
    assert status(settings).pending == 0

    enqueue(settings, kind="decision", endpoint_path="/v1/audit/ingest", payload={"a": 1}, error="boom")

    result = status(settings)
    assert result.pending == 1
    assert result.oldest_pending_age_seconds is not None
    assert result.oldest_pending_age_seconds >= 0
    assert result.dropped_total == 0
    assert result.max_rows == settings.spool_max_rows


def test_retry_cycle_delivers_and_removes_row(mongo_db):
    settings = _settings()
    enqueue(settings, kind="decision", endpoint_path="/v1/audit/ingest", payload={"agent_id": "agent-1"}, error="boom")

    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{_ORACLE_URL}/v1/audit/ingest").mock(return_value=Response(200, json={"id": "ack-1"}))
        result = run_retry_cycle(settings)

    assert result.attempted == 1
    assert result.delivered == 1
    assert result.still_pending == 0
    assert status(settings).pending == 0
    receipts = recent_receipts(settings)
    assert len(receipts) == 1
    assert receipts[0]["oracle_ack"] == "ack-1"
    assert receipts[0]["kind"] == "decision"
    assert receipts[0]["spool_id"]


def test_failed_retry_bumps_attempts_and_reschedules(mongo_db):
    settings = _settings()
    enqueue(settings, kind="decision", endpoint_path="/v1/audit/ingest", payload={"agent_id": "agent-1"}, error="boom")
    due_at = mongo_db["audit_spool"].docs[0]["next_retry_at"]

    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{_ORACLE_URL}/v1/audit/ingest").mock(return_value=Response(500, json={"error": "down"}))
        first = run_retry_cycle(settings, now=due_at)

    assert (first.attempted, first.delivered, first.still_pending) == (1, 0, 1)
    doc = mongo_db["audit_spool"].docs[0]
    assert doc["attempts"] == 1
    assert doc["next_retry_at"] > due_at

    # Not due yet at the original timestamp: nothing attempted.
    assert run_retry_cycle(settings, now=due_at).attempted == 0

    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{_ORACLE_URL}/v1/audit/ingest").mock(return_value=Response(200, json={"id": "ack-2"}))
        second = run_retry_cycle(settings, now=doc["next_retry_at"] + 1)

    assert (second.attempted, second.delivered, second.still_pending) == (1, 1, 0)
    assert recent_receipts(settings)[0]["oracle_ack"] == "ack-2"


def test_cap_refuses_new_reports_and_counts_drops(mongo_db):
    settings = _settings(spool_max_rows=1)
    enqueue(settings, kind="decision", endpoint_path="/v1/audit/ingest", payload={"a": 1}, error="boom")
    enqueue(settings, kind="decision", endpoint_path="/v1/audit/ingest", payload={"a": 2}, error="boom")

    result = status(settings)
    assert result.pending == 1
    assert result.dropped_total == 1


def test_retry_cycle_honors_batch_size(mongo_db):
    settings = _settings(spool_retry_batch_size=1)
    enqueue(settings, kind="decision", endpoint_path="/v1/audit/ingest", payload={"a": 1}, error="boom")
    enqueue(settings, kind="decision", endpoint_path="/v1/audit/ingest", payload={"a": 2}, error="boom")

    with respx.mock(assert_all_called=True) as mock:
        mock.post(f"{_ORACLE_URL}/v1/audit/ingest").mock(return_value=Response(200, json={"id": "ack-3"}))
        result = run_retry_cycle(settings)

    assert (result.attempted, result.delivered, result.still_pending) == (1, 1, 1)


def test_mongodb_backend_requires_uri():
    with pytest.raises(ValueError, match="BCC_SPOOL_MONGODB_URI"):
        _settings(spool_mongodb_uri="")


def test_unknown_backend_is_refused():
    with pytest.raises(ValueError, match="BCC_SPOOL_BACKEND"):
        _settings(spool_backend="carrier-pigeon")
