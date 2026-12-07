"""The typed-call registry's failure, shutdown and race paths, over a stub actor whose
open/run/close can be scripted. The happy paths run the real actor in test_text_calls.py."""

from __future__ import annotations

import asyncio
from typing import cast

import pytest
from structlog.testing import capture_logs

from receptionist.api.text_calls import TextCallRegistry, TextCallSession
from receptionist.brain.call.actor import CallActor, CallResult, OpenResult
from receptionist.core.call.events import CallerHungUp, Event
from receptionist.core.ids import CallId
from receptionist.core.models import EndedBy, Resolution


class StubActor:
    """Stands in for CallActor: records submits and closes; run waits for a hang-up."""

    def __init__(
        self,
        call_id: str = "stub-1",
        *,
        open_error: Exception | None = None,
        run_error: Exception | None = None,
        ignores_hang_up: bool = False,
        finish_seconds: float = 0.0,
        blocked: bool = False,
        close_error: Exception | None = None,
    ) -> None:
        self.blocked = blocked  # a blocked number: opened unanswered, finishes at once
        self.close_error = close_error
        self.call_id = CallId(call_id)
        self.open_error = open_error
        self.run_error = run_error
        self.ignores_hang_up = ignores_hang_up
        self.finish_seconds = finish_seconds  # time from hang-up to the call's end
        self.events: list[Event] = []
        self.close_count = 0
        self.result: CallResult | None = None
        self._hung_up = asyncio.Event()

    async def open(self, raw_number: str) -> OpenResult:
        if self.open_error is not None:
            raise self.open_error
        return OpenResult(self.call_id, answer=not self.blocked)

    def submit(self, event: Event) -> None:
        self.events.append(event)
        if isinstance(event, CallerHungUp) and not self.ignores_hang_up:
            self._hung_up.set()

    async def run(self) -> CallResult:
        if self.run_error is not None:
            raise self.run_error
        if not self.blocked:
            await self._hung_up.wait()
        await asyncio.sleep(self.finish_seconds)
        self.result = CallResult(self.call_id, Resolution.UNRESOLVED, EndedBy.CALLER_HUNG_UP, False)
        return self.result

    async def close(self) -> None:
        self.close_count += 1
        if self.close_error is not None:
            raise self.close_error


class Sessions:
    """Builds sessions around scripted stub actors and counts their closers."""

    def __init__(self, *actors: StubActor) -> None:
        self.actors = list(actors)
        self.closed: list[CallId] = []
        self.release: asyncio.Event | None = None  # when set, building waits for it

    async def build(self) -> TextCallSession:
        if self.release is not None:
            await self.release.wait()
        actor = self.actors.pop(0)

        async def aclose() -> None:
            self.closed.append(actor.call_id)

        return TextCallSession(cast(CallActor, actor), aclose)


async def settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_failed_run_closes_actor_and_session_and_leaves_registry() -> None:
    """Fails if a call whose actor crashes stays registered, keeps its owner-channel rings, or
    is never closed (its call row must still be finished)."""
    actor = StubActor(run_error=RuntimeError("reducer exploded"))
    sessions = Sessions(actor)
    registry = TextCallRegistry(sessions.build)
    with capture_logs() as logs:
        await registry.start("98200")
        await settle()
    assert registry.live_call_count == 0
    assert actor.close_count == 1
    assert sessions.closed == [actor.call_id]
    failures = [log for log in logs if log["event"] == "text_call_failed"]
    assert [(f["error_type"], f["error_message"]) for f in failures] == [
        ("RuntimeError", "reducer exploded")
    ]


async def test_failed_open_discards_actor_and_session_and_raises() -> None:
    """Fails if a call that can't open leaks its supervisor or per-call resources, or is
    registered as live."""
    actor = StubActor(open_error=RuntimeError("caller file failed"))
    sessions = Sessions(actor)
    registry = TextCallRegistry(sessions.build)
    with pytest.raises(RuntimeError, match="caller file failed"):
        await registry.start("98200")
    assert registry.live_call_count == 0
    assert actor.close_count == 1
    assert sessions.closed == [actor.call_id]


async def test_finished_call_is_removed_after_close() -> None:
    """Fails if a hung-up call stays in the registry after its actor has closed."""
    actor = StubActor()
    sessions = Sessions(actor)
    registry = TextCallRegistry(sessions.build)
    started = await registry.start("98200")
    assert registry.live_call_count == 1
    registry.hang_up(started.call_id)
    await settle()
    assert registry.live_call_count == 0
    assert sessions.closed == [actor.call_id]
    with pytest.raises(KeyError):
        registry.hang_up(started.call_id)


async def test_aclose_hangs_up_live_calls_once_and_refuses_new_ones() -> None:
    """Fails if API shutdown leaves typed calls running against a closing pool, hangs up a
    call twice, or accepts a new call after shutdown began."""
    # The first call takes a while to end, so shutdown polls it more than once.
    first, second = StubActor("stub-1", finish_seconds=0.2), StubActor("stub-2")
    sessions = Sessions(first, second)
    registry = TextCallRegistry(sessions.build)
    await registry.start("98200")
    await registry.start("98201")
    await registry.aclose()
    assert registry.live_call_count == 0
    assert [type(e) for e in first.events] == [CallerHungUp]
    assert [type(e) for e in second.events] == [CallerHungUp]
    assert sorted(sessions.closed) == [CallId("stub-1"), CallId("stub-2")]
    with pytest.raises(RuntimeError, match="closed"):
        await registry.start("98202")


async def test_aclose_cancels_a_stuck_call_but_still_closes_it() -> None:
    """Fails if a call that ignores the hang-up blocks shutdown forever, or is cancelled
    without closing the actor (its call row would never be finished)."""
    actor = StubActor(ignores_hang_up=True)
    sessions = Sessions(actor)
    registry = TextCallRegistry(sessions.build)
    await registry.start("98200")
    with capture_logs() as logs:
        await asyncio.wait_for(registry.aclose(timeout_seconds=0.1), timeout=2)
    assert actor.close_count == 1
    assert sessions.closed == [actor.call_id]
    assert registry.live_call_count == 0
    assert [log["event"] for log in logs].count("text_call_shutdown_timed_out") == 1


async def test_start_in_flight_during_aclose_is_hung_up_and_awaited() -> None:
    """Fails if a call whose start was in flight when shutdown began is registered after the
    shutdown snapshot and left running while the pool closes."""
    actor = StubActor()
    sessions = Sessions(actor)
    sessions.release = asyncio.Event()
    registry = TextCallRegistry(sessions.build)
    starting = asyncio.create_task(registry.start("98200"))
    await settle()
    closing = asyncio.create_task(registry.aclose())
    await settle()
    assert not closing.done()  # shutdown waits for the start in flight
    sessions.release.set()
    with pytest.raises(RuntimeError, match="closed while the call was being built"):
        await starting
    await asyncio.wait_for(closing, timeout=2)
    assert actor.close_count == 1
    assert sessions.closed == [actor.call_id]
    assert registry.live_call_count == 0


# --- Call capacity (Plan 3d Task 4) ------------------------------------------------------

from receptionist.adapters.fakes.call_admission import InMemoryCallAdmission  # noqa: E402
from receptionist.brain.call_admission import AdmissionGate  # noqa: E402
from receptionist.brain.ports.call_admission import (  # noqa: E402
    AdmissionUnavailable,
    CallCapacityExceeded,
)
from receptionist.core.call_admission import (  # noqa: E402
    AdmissionConfig,
    CallTransport,
    SlotPhase,
)
from receptionist.core.config import TimeoutConfig  # noqa: E402


def _capacity(slots: int = 2) -> tuple[InMemoryCallAdmission, AdmissionGate]:
    store = InMemoryCallAdmission(AdmissionConfig(slots, 60, 30))
    return store, AdmissionGate(store, TimeoutConfig())


async def _phases(store: InMemoryCallAdmission) -> list[SlotPhase]:
    return [slot.phase for slot in await store.slots()]


async def test_typed_call_holds_an_active_slot_until_its_session_closes() -> None:
    """Fails if a typed call starts without taking capacity, or frees its slot before the
    call finished and its resources closed."""
    store, gate = _capacity()
    actor = StubActor()
    sessions = Sessions(actor)
    registry = TextCallRegistry(sessions.build, gate)
    await registry.start("98200")
    assert await _phases(store) == [SlotPhase.ACTIVE, SlotPhase.FREE]
    (slot, _) = await store.slots()
    assert slot.transport is CallTransport.TEXT_WEB
    registry.hang_up(actor.call_id)
    await settle()
    assert sessions.closed == [actor.call_id]
    assert await _phases(store) == [SlotPhase.FREE, SlotPhase.FREE]


async def test_full_capacity_refuses_before_building_anything() -> None:
    """Fails if a third concurrent call (here: a voice ticket and a typed call already
    holding both slots) builds a session, opens an actor or reaches any model."""
    store, gate = _capacity()
    await store.reserve(CallTransport.VOICE_ROOM)
    await store.reserve(CallTransport.TEXT_WEB)
    sessions = Sessions(StubActor())
    registry = TextCallRegistry(sessions.build, gate)
    with pytest.raises(CallCapacityExceeded):
        await registry.start("98200")
    assert len(sessions.actors) == 1  # never built
    assert registry.live_call_count == 0


async def test_unavailable_capacity_store_refuses_before_building() -> None:
    """Fails if a capacity store outage lets a call start uncounted, or escapes untyped
    instead of the 503 cause."""

    class Broken(InMemoryCallAdmission):
        async def reserve(self, transport: CallTransport):  # type: ignore[no-untyped-def]  # override for the test
            raise TimeoutError

    gate = AdmissionGate(Broken(AdmissionConfig(2, 60, 30)), TimeoutConfig())
    sessions = Sessions(StubActor())
    registry = TextCallRegistry(sessions.build, gate)
    with pytest.raises(AdmissionUnavailable):
        await registry.start("98200")
    assert len(sessions.actors) == 1


async def test_failed_open_releases_its_slot() -> None:
    """Fails if a call that never opened (a definite pre-start failure) keeps capacity."""
    store, gate = _capacity()
    sessions = Sessions(StubActor(open_error=RuntimeError("caller file failed")))
    registry = TextCallRegistry(sessions.build, gate)
    with pytest.raises(RuntimeError):
        await registry.start("98200")
    assert await _phases(store) == [SlotPhase.FREE, SlotPhase.FREE]


async def test_owner_not_set_up_releases_its_slot() -> None:
    """Fails if a start refused for a missing owner profile keeps capacity."""
    store, gate = _capacity()

    async def not_set_up() -> TextCallSession:
        raise LookupError("no owner profile")

    registry = TextCallRegistry(not_set_up, gate)
    with pytest.raises(LookupError):
        await registry.start("98200")
    assert await _phases(store) == [SlotPhase.FREE, SlotPhase.FREE]


async def test_crashed_call_and_shutdown_release_their_slots() -> None:
    """Fails if a call whose actor crashed, or calls ended by API shutdown, keep capacity."""
    store, gate = _capacity()
    sessions = Sessions(StubActor("a", run_error=RuntimeError("boom")), StubActor("b"))
    registry = TextCallRegistry(sessions.build, gate)
    await registry.start("1")
    await registry.start("2")
    await settle()
    assert await _phases(store) == [SlotPhase.FREE, SlotPhase.ACTIVE]
    await registry.aclose()
    assert await _phases(store) == [SlotPhase.FREE, SlotPhase.FREE]


async def test_failed_session_close_keeps_the_slot_and_names_the_recovery() -> None:
    """Fails if capacity is freed although the call's resources didn't close (they may still
    be in use), or the retained slot isn't logged with the operator's recovery step."""
    store, gate = _capacity()
    actor = StubActor()

    async def build() -> TextCallSession:
        async def broken_close() -> None:
            raise RuntimeError("owner channel close failed")

        return TextCallSession(cast(CallActor, actor), broken_close)

    registry = TextCallRegistry(build, gate)
    await registry.start("98200")
    with capture_logs() as logs:
        registry.hang_up(actor.call_id)
        await settle()
    assert await _phases(store) == [SlotPhase.ACTIVE, SlotPhase.FREE]
    retained = [log for log in logs if log["event"] == "call_capacity_retained"]
    assert len(retained) == 1 and "reconcile" in retained[0]["recovery"]


async def test_blocked_typed_call_releases_its_slot() -> None:
    """Fails if a blocked number's typed call (never answered) keeps capacity."""
    store, gate = _capacity()
    sessions = Sessions(StubActor(blocked=True))
    registry = TextCallRegistry(sessions.build, gate)
    started = await registry.start("98200")
    await settle()
    assert started.answered is False
    assert await _phases(store) == [SlotPhase.FREE, SlotPhase.FREE]


async def test_two_voice_calls_refuse_a_typed_start() -> None:
    """Fails if two claimed voice calls don't refuse a typed start before anything is built."""
    store, gate = _capacity()
    for job in ("AJ_1", "AJ_2"):
        permit = await store.reserve(CallTransport.VOICE_ROOM)
        await store.claim(permit.permit_id, job)
    sessions = Sessions(StubActor())
    with pytest.raises(CallCapacityExceeded):
        await TextCallRegistry(sessions.build, gate).start("98200")
    assert len(sessions.actors) == 1


async def test_failed_actor_close_keeps_the_slot() -> None:
    """Fails if a crashed call whose actor couldn't close (its writes may still be running)
    frees capacity anyway (Task 4 review I2): the slot stays held, logged with recovery."""
    store, gate = _capacity()
    actor = StubActor(run_error=RuntimeError("boom"), close_error=RuntimeError("close failed"))
    registry = TextCallRegistry(Sessions(actor).build, gate)
    with capture_logs() as logs:
        await registry.start("98200")
        await settle()
    assert await _phases(store) == [SlotPhase.ACTIVE, SlotPhase.FREE]
    retained = [log for log in logs if log["event"] == "call_capacity_retained"]
    assert [log["reason"] for log in retained] == ["actor_close_failed"]


async def test_uncertain_claim_is_logged_as_retained() -> None:
    """Fails if a claim whose answer was lost (it may have committed) is logged as a
    reservation that will lapse, instead of a retained slot to reconcile (review M1)."""

    class LostReply(InMemoryCallAdmission):
        async def claim(self, permit_id, owner_id):  # type: ignore[no-untyped-def]  # override for the test
            await super().claim(permit_id, owner_id)  # committed...
            raise TimeoutError  # ...but the reply was lost

    store = LostReply(AdmissionConfig(2, 60, 30))
    registry = TextCallRegistry(Sessions(StubActor()).build, AdmissionGate(store, TimeoutConfig()))
    with capture_logs() as logs, pytest.raises(AdmissionUnavailable):
        await registry.start("98200")
    assert await _phases(store) == [SlotPhase.ACTIVE, SlotPhase.FREE]
    retained = [log for log in logs if log["event"] == "call_capacity_retained"]
    assert [log["reason"] for log in retained] == ["claim_uncertain"]
