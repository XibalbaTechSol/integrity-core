"""Receiver-side stripping of prohibited identity and content attributes (port of `identity.rs`)."""

from __future__ import annotations

from typing import Any

_NEVER_STRIP: frozenset[str] = frozenset({"integrity.agent.id"})

_PROHIBITED_EXACT: frozenset[str] = frozenset(
    {
        # Identity
        "user.email",
        "user.full_name",
        "user.name",
        "user.id",
        "user.hash",
        "user.roles",
        "enduser.id",
        "enduser.role",
        "enduser.scope",
        "client.address",
        "host.ip",
        # Prompts and completions
        "gen_ai.prompt",
        "gen_ai.completion",
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.system_instructions",
        "prompt",
        "completion",
        "content",
        "message",
        "text",
        # Tool arguments and results
        "gen_ai.tool.arguments",
        "tool.arguments",
        "tool.result",
        "tool_result",
        "tool_output",
        "arguments",
        "function.arguments",
        # File contents and filenames
        "file.content",
        "file.path",
        "file.name",
        "file.directory",
        "code.filepath",
        # stdout / stderr
        "process.stdout",
        "process.stderr",
        "code.stdout",
        "code.stderr",
        "stdout",
        "stderr",
        # Command lines
        "process.command",
        "process.command_line",
        "process.command_args",
        # URLs and query strings
        "url.full",
        "url.query",
        "url.path",
        "http.url",
        "http.target",
        # Repository names
        "vcs.repository.url.full",
        "vcs.repository.name",
        "vcs.repository.ref.name",
        "repository.name",
        "repository.url",
        # Exception messages and stack traces
        "exception.message",
        "exception.stacktrace",
        "error.message",
        "error.stack",
    }
)

_PROHIBITED_PREFIX: tuple[str, ...] = (
    "process.environment_variable.",
    "user.",
    "enduser.",
)

STRIPPED_KEYS_ATTRIBUTE: str = "integrity.telemetry.stripped"


def _is_prohibited(name: str, path: str) -> bool:
    name_lower = name.lower()
    path_lower = path.lower()
    if name_lower in _NEVER_STRIP or path_lower in _NEVER_STRIP:
        return False
    if name_lower in _PROHIBITED_EXACT or path_lower in _PROHIBITED_EXACT:
        return True
    return any(
        name_lower.startswith(p) or path_lower.startswith(p) for p in _PROHIBITED_PREFIX
    )


def _strip_map(mapping: dict[str, Any], parent: str, removed: list[str]) -> None:
    for name in list(mapping.keys()):
        path = f"{parent}.{name}" if parent else name
        if _is_prohibited(name, path):
            del mapping[name]
            removed.append(path)
            continue
        val = mapping[name]
        if isinstance(val, dict):
            was_empty = len(val) == 0
            _strip_map(val, path, removed)
            if len(val) == 0 and not was_empty:
                del mapping[name]
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    _strip_map(item, path, removed)


def strip_prohibited(value: Any) -> list[str]:
    """Remove prohibited attributes in place; returns sorted, deduplicated dotted paths."""
    removed: list[str] = []
    if isinstance(value, dict):
        _strip_map(value, "", removed)
    return sorted(set(removed))


def sanitize_attributes(value: Any) -> list[str]:
    """`strip_prohibited` plus audit trail under `STRIPPED_KEYS_ATTRIBUTE`."""
    removed = strip_prohibited(value)
    if removed and isinstance(value, dict):
        value[STRIPPED_KEYS_ATTRIBUTE] = list(removed)
    return removed
