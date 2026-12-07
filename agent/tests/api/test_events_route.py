"""The SSE route keeps subscriptions alive through heartbeats and client disconnects."""

from __future__ import annotations

import asyncio
import json

from starlette.requests import Request

from receptionist.adapters.fakes.change_feed import InMemoryChangeFeed
from receptionist.api.app import create_app
from receptionist.api.routes.events import event_stream, get_events
from receptionist.brain.ports.live import ChangeEvent, Resync
from tests.api.conftest import deps_with


async def test_events_route_sends_hello_change_and_heartbeat() -> None:
    """Fails if heartbeats cancel the subscription and the next committed change is lost."""
    changes = InMemoryChangeFeed()
    stream = event_stream(changes, heartbeat_seconds=0.001)
    assert await anext(stream) == "event: hello\ndata: {}\n\n"
    assert await anext(stream) == ": ping\n\n"
    assert await anext(stream) == ": ping\n\n"
    changes.publish(ChangeEvent("calls", "INSERT", "c1", "c1"))
    received = await asyncio.wait_for(anext(stream), 1)
    assert received.startswith("event: change\n")
    assert json.loads(received.split("data: ")[1]) == {
        "table": "calls",
        "op": "INSERT",
        "id": "c1",
        "call_id": "c1",
    }
    changes.publish(Resync("listener_reconnected"))
    received = await anext(stream)
    assert received == 'event: resync\ndata: {"reason": "listener_reconnected"}\n\n'
    await stream.aclose()


async def test_events_route_sets_streaming_and_no_buffer_headers() -> None:
    """Fails if HTTP/proxy buffering prevents changes reaching a live browser tab."""
    app = create_app(deps_with())
    request = Request({"type": "http", "app": app})
    response = await get_events(request)
    assert response.media_type == "text/event-stream"
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert "/api/events" in app.openapi()["paths"]


async def test_disconnect_cancels_the_pending_subscription() -> None:
    """Fails if closing a tab leaves its subscription waiting forever on the feed."""
    closed = asyncio.Event()

    class Feed:
        async def subscribe(self):
            try:
                await asyncio.Future()
                yield Resync("never")
            finally:
                closed.set()

    stream = event_stream(Feed())
    assert await anext(stream) == "event: hello\ndata: {}\n\n"
    await stream.aclose()
    assert closed.is_set()


async def test_disconnect_closes_subscription_when_prefetch_already_completed() -> None:
    """Fails if a completed prefetch leaves a disconnected tab registered until GC."""
    closed = asyncio.Event()

    class Feed:
        async def subscribe(self):
            try:
                while True:
                    yield ChangeEvent("calls", "UPDATE", "c1", "c1")
            finally:
                closed.set()

    stream = event_stream(Feed())
    await anext(stream)
    await anext(stream)
    await asyncio.sleep(0)  # the prefetched read completes while the stream is at yield
    await stream.aclose()
    assert closed.is_set()
