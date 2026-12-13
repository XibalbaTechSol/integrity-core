"""FastAPI handlers for Server-Sent Events (SSE) streaming."""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from integrity_oracle.state import AppState, get_state

router = APIRouter(tags=["stream"])


async def event_generator(
    state: AppState,
    did_filter: str | None = None,
) -> AsyncGenerator[str, None]:
    if not state.stream_broadcaster:
        # Yield single ping and close if broadcaster not configured
        yield f"data: {json.dumps({'event': 'connected', 'did': did_filter})}\n\n"
        return

    sub_id, queue = state.stream_broadcaster.subscribe()
    try:
        yield f"data: {json.dumps({'event': 'connected', 'did': did_filter})}\n\n"
        while True:
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                if did_filter and msg.get("did") != did_filter:
                    continue
                yield f"data: {json.dumps(msg)}\n\n"
            except asyncio.TimeoutError:
                # Send keepalive ping
                yield f": keepalive\n\n"
    except asyncio.CancelledError:
        pass
    finally:
        state.stream_broadcaster.unsubscribe(sub_id)


@router.get("/api/v1/stream")
@router.get("/v1/stream")
async def stream_events(
    request: Request,
    state: AppState = Depends(get_state),
) -> StreamingResponse:
    return StreamingResponse(
        event_generator(state),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/v1/stream/{did}")
@router.get("/v1/agent/{did}/stream")
async def stream_agent(
    did: str,
    request: Request,
    state: AppState = Depends(get_state),
) -> StreamingResponse:
    return StreamingResponse(
        event_generator(state, did_filter=did),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
