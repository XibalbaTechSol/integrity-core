"""Reconstructs nested parent-child OTLP span trees (port of `trace_tree.rs`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

MAX_TREE_DEPTH: int = 500


@dataclass
class OtelSpanRow:
    id: UUID
    agent_id: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: str
    status_code: str
    start_time: datetime
    end_time: datetime
    attributes: Any
    created_at: datetime


@dataclass
class SpanTreeNode:
    id: UUID
    agent_id: str
    span_id: str
    name: str
    kind: str
    status_code: str
    start_time: datetime
    end_time: datetime
    duration_ms: int
    attributes: Any
    children: list[SpanTreeNode] = field(default_factory=list)


@dataclass
class TreeResult:
    roots: list[SpanTreeNode]
    truncated: bool


def build_tree(spans: list[OtelSpanRow]) -> TreeResult:
    """Build one or more root trees from a flat, order-agnostic list of trace spans.

    Iteratively enforces `MAX_TREE_DEPTH` (safe even when `MAX_TREE_DEPTH` is near
    Python's recursion limit) and structurally excludes cycles among non-root spans.
    """
    span_ids = {s.span_id for s in spans}
    children_by_parent: dict[str | None, list[OtelSpanRow]] = {}
    for span in spans:
        effective_parent = (
            span.parent_span_id
            if span.parent_span_id is not None and span.parent_span_id in span_ids
            else None
        )
        children_by_parent.setdefault(effective_parent, []).append(span)

    truncated = False

    def _to_node(span: OtelSpanRow) -> SpanTreeNode:
        delta_ms = int((span.end_time - span.start_time).total_seconds() * 1000)
        return SpanTreeNode(
            id=span.id,
            agent_id=span.agent_id,
            span_id=span.span_id,
            name=span.name,
            kind=span.kind,
            status_code=span.status_code,
            start_time=span.start_time,
            end_time=span.end_time,
            duration_ms=max(0, delta_ms),
            attributes=span.attributes,
            children=[],
        )

    root_spans = children_by_parent.pop(None, [])
    roots = [_to_node(r) for r in root_spans]
    roots.sort(key=lambda r: r.start_time)

    # Iterative BFS/DFS expansion to avoid Python recursion limit issues on 500-deep chains.
    stack: list[tuple[SpanTreeNode, int]] = [(node, 0) for node in roots]
    while stack:
        node, depth = stack.pop()
        if depth >= MAX_TREE_DEPTH:
            if node.span_id in children_by_parent:
                truncated = True
            continue
        child_spans = children_by_parent.pop(node.span_id, [])
        if not child_spans:
            continue
        child_nodes = [_to_node(c) for c in child_spans]
        child_nodes.sort(key=lambda c: c.start_time)
        node.children = child_nodes
        for child_node in child_nodes:
            stack.append((child_node, depth + 1))

    return TreeResult(roots=roots, truncated=truncated)
