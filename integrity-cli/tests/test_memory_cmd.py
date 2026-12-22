"""Tests for `integrity memory add` / `integrity memory search`.

Two properties are worth testing and neither is visible by eye:

1. The command sends the namespace `self`, never a caller-chosen string. The scope has to
   belong to the credential, because a `--namespace` flag is a label a mistyped or copied
   value can point at somebody else's corpus.
2. Every outcome class the rest of the CLI separates stays separated here: a rejected
   token is a definite no (1), an unreachable engine is "can't tell right now" (3), and a
   usage error never masquerades as either.
"""
from __future__ import annotations

import json

import httpx
import pytest
from typer.testing import CliRunner

from integrity_cli import memory_cmd, subject_cmd
from integrity_cli.main import app

runner = CliRunner()

SUBJECT = "did:integrity:agent:abcdefghijklmnopqrstuvwxyz"


def _agent_dir(tmp_path, monkeypatch, subject: str = SUBJECT):
    """A folder holding a minimal v2 subject document."""
    monkeypatch.setenv("INTEGRITY_DID_HOME", str(tmp_path / "keyhome"))
    root = tmp_path / "agent"
    root.mkdir()
    (root / subject_cmd.DID_FILE_NAME).write_text(
        json.dumps(
            {
                "did_file_version": subject_cmd.DID_FILE_VERSION,
                "subject": subject,
                "agent_id": "demo",
                "document": {},
            }
        ),
        encoding="utf-8",
    )
    return root


class Recorder:
    """A stand-in transport: records the requests, replies with a scripted response."""

    def __init__(self, status: int = 200, body: dict | None = None, *, raise_exc: Exception | None = None):
        self.status = status
        self.body = body if body is not None else {}
        self.raise_exc = raise_exc
        self.requests: list[httpx.Request] = []
        self.contents: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.contents.append(request.read().decode() if request.content else "")
        if self.raise_exc is not None:
            raise self.raise_exc
        return httpx.Response(self.status, json=self.body)

    def __enter__(self) -> "Recorder":
        return self

    def __exit__(self, *exc) -> None:
        return None


def _install(monkeypatch, recorder: Recorder) -> Recorder:
    transport = httpx.MockTransport(recorder.handler)
    monkeypatch.setattr(
        memory_cmd, "_http_client", lambda timeout: httpx.Client(transport=transport, timeout=timeout)
    )
    monkeypatch.setenv("CORTEX_TOKEN", "test-token")
    monkeypatch.setenv("CORTEX_URL", "http://cortex.test")
    return recorder


def test_add_sends_self_namespace_and_subject_metadata(tmp_path, monkeypatch):
    root = _agent_dir(tmp_path, monkeypatch)
    rec = _install(monkeypatch, Recorder(201, {"id": "doc-1", "status": "created", "namespace": "subject-abc"}))

    result = runner.invoke(app, ["memory", "add", "hello cortex", "--agent-dir", str(root), "--json"])

    assert result.exit_code == 0, result.stdout + (result.stderr or "")
    assert len(rec.requests) == 1
    sent = rec.requests[0]
    assert sent.method == "POST"
    assert sent.url.path == "/ns/self/document", sent.url.path
    assert sent.headers["authorization"] == "Bearer test-token"
    body = json.loads(rec.contents[0])
    assert body["content"] == "hello cortex"
    assert body["metadata"]["subject"] == SUBJECT
    assert body["metadata"]["source"] == "integrity-cli"
    payload = json.loads(result.stdout)
    assert payload["schema"] == "integrity.cli.memory.add.v1"
    assert payload["ok"] is True
    assert payload["document_id"] == "doc-1"
    # The engine's resolved namespace is echoed back, not the sentinel.
    assert payload["namespace"] == "subject-abc"


def test_add_reads_a_file_and_passes_an_explicit_id(tmp_path, monkeypatch):
    root = _agent_dir(tmp_path, monkeypatch)
    source = tmp_path / "note.md"
    source.write_text("# note\nbody\n", encoding="utf-8")
    rec = _install(monkeypatch, Recorder(201, {"id": "doc-2", "status": "created"}))

    result = runner.invoke(
        app, ["memory", "add", "--file", str(source), "--id", "doc-2", "--agent-dir", str(root), "--json"]
    )

    assert result.exit_code == 0, result.stdout + (result.stderr or "")
    body = json.loads(rec.contents[0])
    assert body["content"] == "# note\nbody\n"
    assert body["id"] == "doc-2"


def test_add_without_a_subject_document_is_a_usage_error(tmp_path, monkeypatch):
    rec = _install(monkeypatch, Recorder(201, {}))
    empty = tmp_path / "empty"
    empty.mkdir()

    result = runner.invoke(app, ["memory", "add", "x", "--agent-dir", str(empty)])

    assert result.exit_code == 2
    assert not rec.requests, "nothing may be sent without a subject document"


def test_a_v1_key_identity_is_a_subject_too(tmp_path, monkeypatch):
    """`hooks install` writes a v1 agent.did.json; its `did` is the subject the engine scopes `self` to."""
    root = tmp_path / "agent"
    root.mkdir()
    did = "did:integrity:" + "ab" * 32
    (root / subject_cmd.DID_FILE_NAME).write_text(json.dumps({
        "did_file_version": 1, "did": did, "public_key_multibase": "z6Mk",
        "agent_id": "opencode", "harness": "opencode", "profile": None,
    }))
    rec = _install(monkeypatch, Recorder(201, {}))

    result = runner.invoke(app, ["memory", "add", "hello", "--agent-dir", str(root)])

    assert result.exit_code == 0, result.stdout
    assert rec.requests[0].url.path == "/ns/self/document"
    assert json.loads(rec.contents[0])["metadata"]["subject"] == did
    assert memory_cmd.read_subject(root)["subject"] == did


def test_add_refuses_an_empty_document(tmp_path, monkeypatch):
    root = _agent_dir(tmp_path, monkeypatch)
    rec = _install(monkeypatch, Recorder(201, {}))

    result = runner.invoke(app, ["memory", "add", "   ", "--agent-dir", str(root)])

    assert result.exit_code == 2
    assert not rec.requests


def test_missing_token_is_a_usage_error_not_a_request(tmp_path, monkeypatch):
    root = _agent_dir(tmp_path, monkeypatch)
    rec = _install(monkeypatch, Recorder(200, {"results": []}))
    monkeypatch.delenv("CORTEX_TOKEN")

    result = runner.invoke(app, ["memory", "search", "anything", "--agent-dir", str(root)])

    assert result.exit_code == 2
    assert not rec.requests, "a tokenless call must not reach the engine"


def test_search_sends_query_limit_and_mode(tmp_path, monkeypatch):
    root = _agent_dir(tmp_path, monkeypatch)
    rec = _install(
        monkeypatch,
        Recorder(200, {"results": [{"id": "c1", "chunk": "a fact", "score": 0.5, "documentId": "d1"}],
                       "engine": {"mode": "hybrid"}}),
    )

    result = runner.invoke(
        app, ["memory", "search", "a fact", "-n", "3", "--mode", "memories", "--agent-dir", str(root), "--json"]
    )

    assert result.exit_code == 0, result.stdout + (result.stderr or "")
    sent = rec.requests[0]
    assert sent.url.path == "/ns/self/search"
    body = json.loads(rec.contents[0])
    assert body == {"query": "a fact", "limit": 3, "searchMode": "memories"}
    payload = json.loads(result.stdout)
    assert payload["count"] == 1
    assert payload["results"][0]["chunk"] == "a fact"


def test_search_rejects_an_unknown_mode_before_sending(tmp_path, monkeypatch):
    root = _agent_dir(tmp_path, monkeypatch)
    rec = _install(monkeypatch, Recorder(200, {"results": []}))

    result = runner.invoke(app, ["memory", "search", "q", "--mode", "everything", "--agent-dir", str(root)])

    assert result.exit_code == 2
    assert not rec.requests


@pytest.mark.parametrize("status,code", [(401, "UNAUTHORIZED"), (403, "FORBIDDEN")])
def test_a_rejected_token_or_namespace_is_a_definite_no(tmp_path, monkeypatch, status, code):
    root = _agent_dir(tmp_path, monkeypatch)
    _install(monkeypatch, Recorder(status, {"error": "namespace 'subject-x' belongs to another subject"}))

    result = runner.invoke(app, ["memory", "search", "q", "--agent-dir", str(root), "--json"])

    assert result.exit_code == 1, result.stdout
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == code
    if status == 403:
        # The refusal must carry the attempted namespace so it is diagnosable.
        assert "subject-x" in payload["error"]["detail"]


def test_an_unreachable_engine_is_unverified_not_a_refusal(tmp_path, monkeypatch):
    root = _agent_dir(tmp_path, monkeypatch)
    _install(monkeypatch, Recorder(raise_exc=httpx.ConnectError("connection refused")))

    result = runner.invoke(app, ["memory", "search", "q", "--agent-dir", str(root), "--json"])

    assert result.exit_code == 3, result.stdout
    assert json.loads(result.stdout)["error"]["code"] == "UNREACHABLE"


def test_a_server_error_is_unverified_not_a_refusal(tmp_path, monkeypatch):
    root = _agent_dir(tmp_path, monkeypatch)
    _install(monkeypatch, Recorder(503, {"error": "busy"}))

    result = runner.invoke(app, ["memory", "search", "q", "--agent-dir", str(root)])

    assert result.exit_code == 3


def test_there_is_no_namespace_option_to_point_at_someone_else(tmp_path, monkeypatch):
    """The scope is the token. A --namespace flag would be a label with no enforcement."""
    root = _agent_dir(tmp_path, monkeypatch)
    _install(monkeypatch, Recorder(200, {"results": []}))

    result = runner.invoke(
        app, ["memory", "search", "q", "--namespace", "agent-agy", "--agent-dir", str(root)]
    )

    assert result.exit_code == 2, "an unknown option must be a usage error, not a silent fallback"
    assert "namespace" in (result.stdout + (result.stderr or "")).lower()


def test_the_engine_is_the_only_place_a_scope_can_come_from(tmp_path, monkeypatch):
    """Two subjects, same engine, same request path: only the token differs."""
    root = _agent_dir(tmp_path, monkeypatch)
    rec = _install(monkeypatch, Recorder(200, {"results": []}))
    runner.invoke(app, ["memory", "search", "q", "--agent-dir", str(root)])
    monkeypatch.setenv("CORTEX_TOKEN", "another-token")
    runner.invoke(app, ["memory", "search", "q", "--agent-dir", str(root)])

    assert [r.url.path for r in rec.requests] == ["/ns/self/search", "/ns/self/search"]
    assert [r.headers["authorization"] for r in rec.requests] == [
        "Bearer test-token",
        "Bearer another-token",
    ]
