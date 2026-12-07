import asyncio
import io
from datetime import UTC, datetime

import pytest

from receptionist.adapters.fakes import call_runtime as new_fakes
from receptionist.adapters.fakes.call_runtime import FakeClock
from receptionist.adapters.system_clock import SystemClock
from receptionist.brain.ports.call_context import current_write_sink
from receptionist.brain.ports.storage import (
    EntryPoint,
    NewCall,
    PermanentStorageError,
    Speaker,
    TransientStorageError,
    TurnRecord,
)
from receptionist.core.ids import CallId
from receptionist.core.triage.notices import OwnerNotice
from receptionist.core.triage.types import NoticeKind
from receptionist.textmode.console import ConsoleOwnerPhone, PrintSpeechOutput
from receptionist.textmode.timers import ManualCallTimers
from tests.contracts import runtime_contract as rc

CLOCKS = [FakeClock, SystemClock]


@pytest.mark.parametrize("make", CLOCKS, ids=["fake", "system"])
def test_clocks_meet_contract(make) -> None:  # type: ignore[no-untyped-def]  # test double; types come from the port it imitates
    """Fails if a clock gives naive or backwards time."""
    rc.contract_clock_utc_and_monotonic(make)


# --- Call runtime ports (runtime Task 7) ------------------------------------------------

NEW_TIMERS = [new_fakes.FakeTimers, ManualCallTimers]
NEW_CHANNELS = [new_fakes.FakeOwnerChannel, lambda: ConsoleOwnerPhone(io.StringIO())]
NEW_SPEECH = [new_fakes.FakeSpeechOutput, lambda: PrintSpeechOutput(io.StringIO())]
CALL = CallId("c1")


@pytest.mark.parametrize("make", NEW_TIMERS, ids=["fake", "manual"])
@pytest.mark.parametrize(
    "contract",
    [
        rc.contract_timer_fire_carries_generation,
        rc.contract_restarted_timer_fires_once_with_latest_generation,
        rc.contract_cancelled_timers_never_fire,
        rc.contract_unbound_timer_fire_fails_loudly,
    ],
    ids=lambda c: c.__name__,
)
def test_new_timers_meet_contract(contract, make) -> None:  # type: ignore[no-untyped-def]  # parametrised contract runner
    """Fails if the text-mode call timers drift from the fake the executor tests rely on."""
    contract(make)


@pytest.mark.parametrize("make", NEW_CHANNELS, ids=["fake", "console"])
@pytest.mark.parametrize(
    "contract",
    [
        rc.contract_owner_answer_carries_ring_id,
        rc.contract_new_owner_answers_only_while_ringing,
        rc.contract_cancelled_ring_cannot_be_answered_new,
        rc.contract_cancel_of_other_ring_keeps_current,
        rc.contract_retried_ring_stays_answerable,
        rc.contract_unbound_owner_answer_fails_loudly,
        rc.contract_notify_returns,
        rc.contract_notify_system,
    ],
    ids=lambda c: c.__name__,
)
async def test_new_owner_channels_meet_contract(contract, make) -> None:  # type: ignore[no-untyped-def]  # parametrised contract runner
    """Fails if the console owner phone drifts from the fake owner channel."""
    await contract(make)


@pytest.mark.parametrize("make", NEW_SPEECH, ids=["fake", "print"])
async def test_new_speech_outputs_meet_contract(make) -> None:  # type: ignore[no-untyped-def]  # parametrised contract runner
    """Fails if a speech output for the new runtime can't speak and stop."""
    await rc.contract_speech_speak_then_stop(make)


async def test_ring_upserts_by_ring_id() -> None:
    """Fails if a retried ring shows the owner a second card for the same ring."""
    output = io.StringIO()
    phone = ConsoleOwnerPhone(output)
    phone.bind(lambda event: None)
    await phone.ring(CALL, "r1", 1, rc.NEW_CARD)
    await phone.ring(CALL, "r1", 2, rc.NEW_CARD)
    assert output.getvalue().count("Owner's phone ringing") == 1
    await phone.ring(CALL, "r2", 1, rc.NEW_CARD)
    assert output.getvalue().count("Owner's phone ringing") == 2


async def test_console_notice_is_printed() -> None:
    """Fails if a notice sent to the owner never shows in text mode."""
    output = io.StringIO()
    phone = ConsoleOwnerPhone(output)
    await phone.notify(
        CALL,
        "e1",
        OwnerNotice("c1:call", NoticeKind.MESSAGE, "Rahul called.", None, (), None, ()),
    )
    assert "Rahul called." in output.getvalue()
    assert "priority" not in output.getvalue()


async def test_hang_mode_never_returns() -> None:
    """Fails if a fake in hang mode returns, so hung-adapter tests would prove nothing."""
    channel = new_fakes.FakeOwnerChannel("hang")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(channel.ring(CALL, "r1", 1, rc.NEW_CARD), 0.05)
    assert channel.calls == ["ring:r1:1"]
    assert not channel.answer(True)


async def test_fail_mode_raises_and_records_every_attempt() -> None:
    """Fails if a failing fake stops recording attempts, so retry counts can't be asserted,
    or a failed ring still shows a card the owner could answer."""
    channel = new_fakes.FakeOwnerChannel("fail")
    channel.bind(lambda event: None)
    for _ in range(2):
        with pytest.raises(new_fakes.FakeAdapterError, match="ring"):
            await channel.ring(CALL, "r1", 1, rc.NEW_CARD)
    with pytest.raises(new_fakes.FakeAdapterError, match="cancel"):
        await channel.cancel(CALL, "r1")
    assert channel.calls == ["ring:r1:1", "ring:r1:1", "cancel:r1"]
    assert not channel.answer(True)


async def test_fail_times_counts_per_method() -> None:
    """Fails if `fail_times` stops failing after the wrong number of tries, or one method's
    failures use up another's."""
    channel = new_fakes.FakeOwnerChannel(fail_times=2)
    notice = OwnerNotice("c1:call", NoticeKind.MESSAGE, "Hi.", None, (), None, ())
    for _ in range(2):
        with pytest.raises(new_fakes.FakeAdapterError):
            await channel.notify(CALL, "e1", notice)
    await channel.notify(CALL, "e1", notice)
    with pytest.raises(new_fakes.FakeAdapterError):
        await channel.ring(CALL, "r1", 1, rc.NEW_CARD)
    assert channel.notices == [("e1", notice)]


async def test_speech_mode_set_per_method() -> None:
    """Fails if a per-method mode can't hang only `stop()` while `speak()` keeps working
    (the hung-stop case of review focus 2)."""
    speech = new_fakes.FakeSpeechOutput(method_modes={"stop": "hang"})
    await speech.speak("u1", "Hello.")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(speech.stop(), 0.05)
    assert speech.spoken == [("u1", "Hello.")]
    assert speech.calls == ["speak:u1", "stop"]
    assert speech.stops == 0


async def test_speech_fail_mode_plays_nothing() -> None:
    """Fails if a failing speech output still reports the sentence as played."""
    speech = new_fakes.FakeSpeechOutput("fail")
    with pytest.raises(new_fakes.FakeAdapterError, match="speak"):
        await speech.speak("u1", "Hello.")
    assert speech.spoken == []


def test_unknown_method_mode_fails_loudly() -> None:
    """Fails if a typo in a per-method mode is ignored, so the test runs without its fault."""
    with pytest.raises(ValueError, match="sepak"):
        new_fakes.FakeSpeechOutput(method_modes={"sepak": "fail"})


def test_negative_fail_times_fails_loudly() -> None:
    """Fails if a negative failure count is accepted and silently means 'never fail'."""
    with pytest.raises(ValueError, match="fail_times"):
        new_fakes.FakeOwnerChannel(fail_times=-1)


def _new_call() -> NewCall:
    return NewCall(
        CALL,
        None,
        "+919990000101",
        None,
        "v1",
        datetime(2026, 11, 15, tzinfo=UTC),
        entry_point=EntryPoint.TEXT,
    )


async def test_call_store_fail_mode_raises_transient_error() -> None:
    """Fails if the fake store fails with an error the write queue can't classify (the port
    allows only TransientStorageError and PermanentStorageError)."""
    store = new_fakes.FakeCallStore(fail_times=1)
    with pytest.raises(TransientStorageError, match="create"):
        await store.create(_new_call())
    await store.create(_new_call())
    assert store.calls == ["create:c1", "create:c1"]
    assert store.committed == ["create:c1"]
    assert (await store.store.load_for_post_call(CALL)).call.call_id == CALL


async def test_call_store_hang_per_method_leaves_others_working() -> None:
    """Fails if hanging one store method also blocks the others (a hung append must not stop
    the call record)."""
    store = new_fakes.FakeCallStore(method_modes={"append_turn": "hang"})
    await asyncio.wait_for(store.create(_new_call()), 1)
    turn = TurnRecord(1, 1, Speaker.CALLER, "Hello", "en", False, {})
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(store.append_turn(CALL, turn), 0.05)
    bundle = await asyncio.wait_for(store.load_for_post_call(CALL), 1)
    assert bundle.turns == ()


async def test_write_sink_inherited_by_tasks_and_unbound_outside_a_call() -> None:
    """Fails if an LLM call made outside a call sees a write sink, or a task started inside a
    call doesn't inherit the call's sink (its LLM rows would bypass the write queue)."""
    seen: list[object] = []

    class Sink:
        def put(self, item: object) -> None:
            seen.append(item)

    assert current_write_sink.get() is None
    sink = Sink()

    async def read_sink() -> object:
        return current_write_sink.get()

    token = current_write_sink.set(sink)  # type: ignore[arg-type]  # minimal WriteSink double
    try:
        assert await asyncio.create_task(read_sink()) is sink
    finally:
        current_write_sink.reset(token)
    assert current_write_sink.get() is None


async def test_call_store_fail_calls_spans_methods() -> None:
    """Fails if a store outage can't be scripted across mixed writes (the write queue's
    outage breaker sees one outage, not one per method)."""
    store = new_fakes.FakeCallStore(fail_calls=2)
    turn = TurnRecord(1, 1, Speaker.CALLER, "Hello", "en", False, {})
    with pytest.raises(TransientStorageError):
        await store.create(_new_call())
    await store.store.create(_new_call())
    with pytest.raises(TransientStorageError):
        await store.append_turn(CALL, turn)
    await store.append_turn(CALL, turn)
    assert store.calls == ["create:c1", "append_turn:1", "append_turn:1"]
    assert store.committed == ["append_turn:1"]


async def test_call_store_permanent_error_mode() -> None:
    """Fails if a test can't make the store reject a write permanently (constraint or
    foreign-key violation), so the drop-at-once path goes untested."""
    store = new_fakes.FakeCallStore("fail", error="permanent")
    with pytest.raises(PermanentStorageError, match="create"):
        await store.create(_new_call())


async def test_call_store_commit_log_can_be_shared() -> None:
    """Fails if commit order across the call store and another store can't be observed, so
    'the post-call job comes after the last turn' can't be asserted."""
    shared: list[str] = ["before"]
    store = new_fakes.FakeCallStore(commit_log=shared)
    await store.create(_new_call())
    assert shared == ["before", "create:c1"]
    assert store.committed is shared


def test_unknown_store_error_kind_fails_loudly() -> None:
    """Fails if a typo in the error kind silently falls back to transient errors."""
    with pytest.raises(ValueError, match="fatal"):
        new_fakes.FakeCallStore(error="fatal")  # type: ignore[arg-type]  # deliberately invalid


async def test_console_notice_prints_kind_and_options() -> None:
    """Fails if a text-mode notice hides its kind or the choices the owner can answer with
    (keep or revert after the automatic mode step)."""
    from receptionist.core.triage.types import NoticeChoice

    output = io.StringIO()
    phone = ConsoleOwnerPhone(output)
    notice = OwnerNotice(
        "c1:mode",
        NoticeKind.MODE_CHANGED,
        "Set to Busy.",
        None,
        (),
        None,
        (NoticeChoice.KEEP, NoticeChoice.REVERT),
    )
    await phone.notify(CALL, "e1", notice)
    assert "[NOTICE] (mode_changed) Set to Busy. [keep / revert]" in output.getvalue()
