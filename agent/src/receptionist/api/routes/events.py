"""Server-Sent Events carry ID-only changes, reconnect resyncs and keepalive comments."""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import asdict

from fastapi import APIRouter, Request
from starlette.responses import StreamingResponse

from receptionist.api.deps import ApiDeps
from receptionist.brain.ports.live import ChangeFeed, Resync

router = APIRouter()
HEARTBEAT_SECONDS = 15.0


async def event_stream(
    changes: ChangeFeed, heartbeat_seconds: float = HEARTBEAT_SECONDS
) -> AsyncIterator[str]:
    subscription = changes.subscribe()
    pending = asyncio.ensure_future(anext(subscription))
    try:
        # Subscribe before hello becomes visible: a tab can refetch immediately on hello.
        await asyncio.sleep(0)
        yield "event: hello\ndata: {}\n\n"
        while True:
            completed, _ = await asyncio.wait({pending}, timeout=heartbeat_seconds)
            if not completed:
                yield ": ping\n\n"
                continue  # do not cancel __anext__: that would close the subscription
            try:
                change = pending.result()
            except StopAsyncIteration:
                return
            pending = asyncio.ensure_future(anext(subscription))
            name = "resync" if isinstance(change, Resync) else "change"
            yield f"event: {name}\ndata: {json.dumps(asdict(change))}\n\n"
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await subscription.aclose()


@router.get(
    "/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def get_events(request: Request) -> StreamingResponse:
    deps: ApiDeps = request.app.state.deps
    return StreamingResponse(
        event_stream(deps.changes),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
