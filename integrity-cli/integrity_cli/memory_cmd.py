"""`integrity memory`: read and write only this subject's Cortex memory.

The third command in the loop the identity v2 work implies:

    integrity init          create a subject: 1 document, 4 keys, agent.did.json
    integrity register      prove possession to the Oracle
    integrity memory ...    read and write this subject's memory

Why this does not take a namespace argument
-------------------------------------------

A `--namespace` flag would be a label, not a scope: whatever the process passes is
what it gets, so a mistyped or copied value reads another agent's corpus. Instead the
CLI resolves the subject from the folder's `agent.did.json` and asks the Cortex engine
for the namespace `self`. The engine derives that name from the authenticated token's
principal (`subject-<sha256(subject)[:32]>`, see `super_cortex.scope.subject_namespace`),
so the scope belongs to the credential, not to a string this process chose. A caller
that guesses another subject's namespace gets a 403 naming the namespace it tried.

Boundary, stated because it is easy to overclaim: this is scope enforcement plus an
audit trail at the engine. The engine runs as the same Unix user as the agent, so an
agent that can execute code can still read the engine's token file and database
directly. It stops accidental and parameter-level cross-reads; it is not isolation.

What is deliberately NOT here
-----------------------------

No signing. A memory written by this command is attributable to the token's principal
in the engine's access log, but it is not a signed envelope, so nothing in this path may
be presented as `declared_intent` or as Behavioral Commitment Chain evidence.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

import httpx
import typer

from . import config, output
from .subject_cmd import DID_FILE_NAME, DID_FILE_VERSION

# The one namespace name a caller is allowed to invent: the engine resolves it from the
# token's principal. Kept short and ASCII so it survives any proxy in the path.
SELF_NAMESPACE = "self"

DEFAULT_TIMEOUT = 20.0

memory_app = typer.Typer(
    help="Cortex memory scoped to this agent's subject (requires a Cortex token)"
)


class MemoryError(Exception):
    """A memory command failed with a classified outcome."""

    def __init__(self, detail: str, *, code: str, exit_code: int, **extra: Any):
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.exit_code = exit_code
        self.extra = extra


def _endpoint(url: Optional[str], token: Optional[str]) -> tuple[str, str]:
    """(base_url, token) with the command's own flags winning over everything else."""
    base = (
        url
        or config.get_config_value("CORTEX_URL")
        or os.getenv("SUPERMEMORY_URL")
        or ""
    ).rstrip("/")
    bearer = (
        token
        or config.get_config_value("CORTEX_TOKEN")
        or os.getenv("SUPERMEMORY_API_KEY")
        or ""
    )
    if not base:
        raise MemoryError(
            "no Cortex URL configured; set CORTEX_URL (or run `integrity config set CORTEX_URL ...`)",
            code="NO_ENDPOINT",
            exit_code=output.EXIT_USAGE,
        )
    if not bearer:
        raise MemoryError(
            "no Cortex token configured; set CORTEX_TOKEN (or run "
            "`integrity config set CORTEX_TOKEN ...`). The token, not a namespace "
            "argument, is what binds this command to one subject's memory.",
            code="NO_TOKEN",
            exit_code=output.EXIT_USAGE,
        )
    return base, bearer


def read_subject(folder: Path) -> dict[str, Any]:
    """The subject document this folder identifies as, or a classified refusal."""
    path = Path(folder).expanduser().resolve() / DID_FILE_NAME
    if not path.exists():
        raise MemoryError(
            f"{path} not found; run `integrity init` in this folder first",
            code="NO_SUBJECT",
            exit_code=output.EXIT_USAGE,
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MemoryError(
            f"{path} is unreadable or corrupt: {exc}",
            code="BAD_SUBJECT_FILE",
            exit_code=output.EXIT_USAGE,
        ) from exc
    subject = payload.get("subject")
    if payload.get("did_file_version") != DID_FILE_VERSION and isinstance(payload.get("did"), str):
        # A v1 key identity (the agent.did.json `hooks install` writes) is still
        # one subject: the engine derives `self` from whatever subject string the
        # token's principal is bound to, and a did:integrity:<fingerprint> key DID
        # is that string. The file version only decides which field carries it.
        subject = payload["did"]
    if not subject:
        raise MemoryError(
            f"{path} names no subject or did; run `integrity init` or `integrity hooks install`",
            code="NO_SUBJECT",
            exit_code=output.EXIT_USAGE,
        )
    payload["subject"] = subject
    payload["_path"] = str(path)
    return payload


def _http_client(timeout: float) -> httpx.Client:
    """The one seam tests replace; production always builds a real client."""
    return httpx.Client(timeout=timeout)


def _call(
    method: str,
    path: str,
    *,
    base: str,
    token: str,
    payload: Optional[dict[str, Any]] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """One Cortex request with the outcome classes this CLI reports elsewhere."""
    url = f"{base}{path}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        with _http_client(timeout) as client:
            response = client.request(method, url, json=payload, headers=headers)
    except httpx.TimeoutException as exc:
        raise MemoryError(
            f"Cortex did not answer within {timeout:g}s at {url}",
            code="TIMEOUT",
            exit_code=output.EXIT_UNVERIFIED,
        ) from exc
    except httpx.HTTPError as exc:
        raise MemoryError(
            f"Cortex unreachable at {base}: {exc}",
            code="UNREACHABLE",
            exit_code=output.EXIT_UNVERIFIED,
        ) from exc

    if response.status_code == 401:
        raise MemoryError(
            "Cortex rejected the token (401). The token is the scope: check CORTEX_TOKEN "
            "against the engine's principals file.",
            code="UNAUTHORIZED",
            exit_code=output.EXIT_NO,
        )
    if response.status_code == 403:
        detail = _error_detail(response)
        raise MemoryError(
            f"Cortex refused this namespace for this token (403){': ' + detail if detail else ''}",
            code="FORBIDDEN",
            exit_code=output.EXIT_NO,
            response=detail,
        )
    if response.status_code >= 500:
        raise MemoryError(
            f"Cortex answered {response.status_code}: {_error_detail(response)}",
            code="SERVER_ERROR",
            exit_code=output.EXIT_UNVERIFIED,
        )
    if response.status_code >= 400:
        raise MemoryError(
            f"Cortex refused the request ({response.status_code}): {_error_detail(response)}",
            code="BAD_REQUEST",
            exit_code=output.EXIT_NO,
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise MemoryError(
            f"Cortex returned non-JSON body at {url}",
            code="BAD_RESPONSE",
            exit_code=output.EXIT_UNVERIFIED,
        ) from exc
    return body if isinstance(body, dict) else {"result": body}


def _error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(body, dict):
        return str(body.get("error") or body.get("detail") or "")[:200]
    return ""


def _fail(rep: output.Reporter, exc: MemoryError) -> None:
    rep.fail(exc.exit_code, exc.detail, code=exc.code, **exc.extra)


@memory_app.command("add")
def add(
    text: Optional[str] = typer.Argument(None, help="Text to store; omit when using --file"),
    file: Optional[Path] = typer.Option(
        None, "--file", "-f", exists=True, dir_okay=False, readable=True,
        help="Read the content from a file instead of an argument",
    ),
    doc_id: Optional[str] = typer.Option(None, "--id", help="Document id (Cortex derives one when omitted)"),
    title: Optional[str] = typer.Option(None, "--title", help="Optional title recorded as metadata"),
    agent_dir: Path = typer.Option(
        Path("."), "--agent-dir", help="Folder holding agent.did.json (default: current folder)"
    ),
    cortex_url: Optional[str] = typer.Option(None, "--cortex-url", help="Override CORTEX_URL"),
    token: Optional[str] = typer.Option(None, "--token", help="Override CORTEX_TOKEN (prefer the env or config)"),
    timeout: float = typer.Option(DEFAULT_TIMEOUT, "--timeout", help="Request timeout in seconds"),
    json_output: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
) -> None:
    """Write one document to this subject's Cortex namespace."""
    rep = output.Reporter("memory", "add", json_mode=json_output)
    try:
        subject = read_subject(agent_dir)
        content = Path(file).read_text(encoding="utf-8") if file is not None else (text or "")
        if not content.strip():
            raise MemoryError(
                "nothing to store: pass text or --file", code="EMPTY", exit_code=output.EXIT_USAGE
            )
        base, bearer = _endpoint(cortex_url, token)
        metadata: dict[str, Any] = {
            "subject": subject["subject"],
            "agent_id": subject.get("agent_id") or "",
            "source": "integrity-cli",
        }
        if title:
            metadata["title"] = title
        body: dict[str, Any] = {"content": content, "metadata": metadata}
        if doc_id:
            body["id"] = doc_id
        result = _call(
            "POST", f"/ns/{SELF_NAMESPACE}/document",
            base=base, token=bearer, payload=body, timeout=timeout,
        )
    except MemoryError as exc:
        _fail(rep, exc)
        return

    landed = result.get("namespace") or SELF_NAMESPACE
    doc = result.get("id") or result.get("documentId") or doc_id or ""
    rep.result({
        "ok": True,
        "subject": subject["subject"],
        "namespace": landed,
        "document_id": doc,
        "status": result.get("status", ""),
        "did_file": subject["_path"],
    })
    if not json_output:
        rep.info(f"stored       {doc or '(no id returned)'}")
        rep.info(f"namespace    {landed}")
        rep.info(f"subject      {subject['subject']}")


@memory_app.command("search")
def search(
    query: str = typer.Argument(..., help="What to look for"),
    limit: int = typer.Option(10, "--limit", "-n", min=1, max=100, help="Maximum hits"),
    mode: str = typer.Option(
        "hybrid", "--mode",
        help="hybrid (chunks), memories (learned), combined (both), lexical, vector",
    ),
    agent_dir: Path = typer.Option(
        Path("."), "--agent-dir", help="Folder holding agent.did.json (default: current folder)"
    ),
    cortex_url: Optional[str] = typer.Option(None, "--cortex-url", help="Override CORTEX_URL"),
    token: Optional[str] = typer.Option(None, "--token", help="Override CORTEX_TOKEN (prefer the env or config)"),
    timeout: float = typer.Option(DEFAULT_TIMEOUT, "--timeout", help="Request timeout in seconds"),
    json_output: bool = typer.Option(False, "--json", help=output.JSON_OPTION_HELP),
) -> None:
    """Search this subject's Cortex namespace."""
    rep = output.Reporter("memory", "search", json_mode=json_output)
    allowed_modes = {"hybrid", "memories", "combined", "lexical", "vector", "chunks"}
    if mode not in allowed_modes:
        rep.fail(
            output.EXIT_USAGE,
            f"unknown --mode {mode!r}; choose one of {', '.join(sorted(allowed_modes))}",
            code="BAD_MODE",
        )
    try:
        subject = read_subject(agent_dir)
        base, bearer = _endpoint(cortex_url, token)
        result = _call(
            "POST", f"/ns/{SELF_NAMESPACE}/search",
            base=base, token=bearer,
            payload={"query": query, "limit": limit, "searchMode": mode},
            timeout=timeout,
        )
    except MemoryError as exc:
        _fail(rep, exc)
        return

    hits = result.get("results") or []
    rep.result({
        "ok": True,
        "subject": subject["subject"],
        "namespace": result.get("namespace") or SELF_NAMESPACE,
        "query": query,
        "mode": mode,
        "count": len(hits),
        "results": hits,
        "engine": result.get("engine", {}),
    })
    if not json_output:
        if not hits:
            rep.info(f"no hits in this subject's memory for {query!r}")
            return
        for hit in hits:
            text = hit.get("chunk") or hit.get("content") or hit.get("memory") or ""
            score = hit.get("score")
            label = hit.get("documentId") or hit.get("id") or ""
            prefix = f"{float(score):.4f}  " if isinstance(score, (int, float)) else ""
            rep.info(f"{prefix}{label}")
            rep.info("    " + " ".join(str(text).split())[:300])
