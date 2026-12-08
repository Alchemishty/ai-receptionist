"""The screening runner: one task per turn, a typed result event for every screening that
isn't cancelled, and nothing at all for one that is (runtime design §7.7)."""

from __future__ import annotations

import asyncio
import time
from typing import cast

import anthropic
import pytest
import structlog

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.storage import InMemoryCallStore, InMemoryStores, in_memory_stores
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.brain.call.screening_runner import ScreeningRunner
from receptionist.brain.ports.models import ChatModel, InvalidModelOutput, ModelRole
from receptionist.brain.ports.storage import Speaker
from receptionist.brain.screener import Screener, ScreenerError
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.call import events as ev
from receptionist.core.config import TimeoutConfig
from receptionist.core.models import CallerFile
from tests.adapters.sdk_double import ParsedResponse, SdkDouble
from tests.brain.test_screener import loaded_directory, screened
from tests.core.factories import CONFIG, caller_file

TURN = [TranscriptLine(Speaker.CALLER, "Rahul here", "en")]
TIMEOUTS = TimeoutConfig(db_query_ms=100)
JOIN_MS = 2000  # a runner that never finishes fails the test instead of hanging it


class _Harness:
    def __init__(self, screener: Screener) -> None:
        self.events: list[ev.Event] = []
        self.runner = ScreeningRunner(screener, self.events.append)

    def run(self, turn_index: int = 1, file: CallerFile | None = None) -> None:
        self.runner.run(turn_index, TURN, file or caller_file())

    def for_turn(self, turn_index: int) -> list[ev.Event]:
        return [
            e
            for e in self.events
            if isinstance(e, ev.ScreeningCompleted | ev.ScreeningFailed)
            and e.turn_index == turn_index
        ]


async def _stores() -> InMemoryStores:
    return in_memory_stores()


async def _screener(model: object, stores: InMemoryStores) -> Screener:
    """A screener over a model double."""
    return Screener(
        cast(ChatModel, model),  # test doubles implement the port structurally
        await loaded_directory(stores),
        CONFIG,
        TIMEOUTS,
        RecordingTracer(),
    )


def _anthropic_model(sdk: SdkDouble, calls: InMemoryCallStore) -> AnthropicChatModel:
    """The real model adapter over the SDK double, so cancellation is recorded as in a call."""
    return AnthropicChatModel(
        cast(anthropic.AsyncAnthropic, sdk),  # SdkDouble has just the SDK surface the adapter uses
        {role: "claude-haiku-5-5" for role in ModelRole},
        calls,
    )


async def test_completed_screening_is_submitted() -> None:
    """Fails if a successful screening's result never reaches the call as an event, so the
    call can't decide on it."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [screened(name="Rahul")]})
    harness = _Harness(await _screener(model, await _stores()))
    async with asyncio.TaskGroup() as group:
        harness.runner.attach(group)
        harness.run(3)
        await harness.runner.join(JOIN_MS)
    [event] = harness.for_turn(3)
    assert isinstance(event, ev.ScreeningCompleted)
    assert event.claim.raw.name == "Rahul"
    assert not harness.runner.active()


async def test_invalid_output_reports_failure_not_empty_claims() -> None:
    """Fails if malformed model output becomes empty claims (a confident-looking "nothing")
    instead of ScreeningFailed(invalid_output) (design §7.7)."""
    model = FakeChatModel(structured={ModelRole.SCREENER: [InvalidModelOutput("bad json")]})
    harness = _Harness(await _screener(model, await _stores()))
    async with asyncio.TaskGroup() as group:
        harness.runner.attach(group)
        harness.run(1)
        await harness.runner.join(JOIN_MS)
    assert harness.for_turn(1) == [
        ev.ScreeningFailed(1, ev.ScreenerFailure(ev.ScreenerStage.INVALID_OUTPUT))
    ]


async def test_cancel_reports_nothing_after_end() -> None:
    """Fails if a cancelled screening still reports a result (a stale event after the call
    has ended), or its LLM row isn't stored as `cancelled`."""
    sdk = SdkDouble()
    sdk.delay_seconds = 5
    sdk.parse_response = ParsedResponse(screened())
    calls = InMemoryCallStore()
    model = _anthropic_model(sdk, calls)
    harness = _Harness(await _screener(model, await _stores()))
    async with asyncio.TaskGroup() as group:
        harness.runner.attach(group)
        harness.run(1)
        await asyncio.sleep(0.02)
        harness.runner.cancel(1)
        harness.runner.cancel(1)  # idempotent
        await harness.runner.join(JOIN_MS)
    await model.flush()
    assert harness.events == []
    assert not harness.runner.active()
    [record] = await calls.unattached_llm_calls(10)
    assert record.result == "cancelled"


async def test_newer_turn_does_not_cancel_older() -> None:
    """Fails if starting a newer turn's screening cancels or replaces an older one; the older
    result must still arrive, to be recorded (spec §7.2, design §5 rule 5)."""
    model = FakeChatModel(
        structured={ModelRole.SCREENER: [screened(name="Rahul"), screened(name="Rohan")]}
    )
    harness = _Harness(await _screener(model, await _stores()))
    async with asyncio.TaskGroup() as group:
        harness.runner.attach(group)
        harness.run(1)
        harness.run(2)
        await harness.runner.join(JOIN_MS)
    assert [type(e) for e in harness.for_turn(1)] == [ev.ScreeningCompleted]
    assert [type(e) for e in harness.for_turn(2)] == [ev.ScreeningCompleted]


class _BrokenScreener:
    """A screener with a bug: it raises something that isn't a ScreenerError."""

    async def screen(self, *args: object) -> ev.ScreeningCompleted:
        raise KeyError("bug")


async def test_runner_bug_becomes_failure_event() -> None:
    """Fails if an unexpected exception in a screening escapes its task (cancelling every
    sibling task in the call's group) instead of becoming ScreeningFailed, with an error log."""
    # the runner calls only screen(), which the double implements
    harness = _Harness(cast(Screener, _BrokenScreener()))
    sibling_ran = asyncio.Event()

    async def sibling() -> None:
        await asyncio.sleep(0.05)
        sibling_ran.set()

    with structlog.testing.capture_logs() as logs:
        async with asyncio.TaskGroup() as group:
            harness.runner.attach(group)
            group.create_task(sibling())
            harness.run(1)
            await harness.runner.join(JOIN_MS)
    assert sibling_ran.is_set()
    assert harness.for_turn(1) == [
        ev.ScreeningFailed(1, ev.ScreenerFailure(ev.ScreenerStage.MATCH))
    ]
    [crash] = [r for r in logs if r["event"] == "command_failed"]
    assert crash["log_level"] == "error"
    assert crash["error_type"] == "KeyError"


async def test_run_before_attach_raises() -> None:
    """Fails if a screening started before the runner has a task group is silently lost."""
    harness = _Harness(await _screener(FakeChatModel(), await _stores()))
    with pytest.raises(RuntimeError, match="attach"):
        harness.run(1)


async def test_same_turn_twice_raises() -> None:
    """Fails if a second screening for a turn that is already running is started, so two
    results arrive for one turn."""
    sdk = SdkDouble()
    sdk.delay_seconds = 5
    model = _anthropic_model(sdk, InMemoryCallStore())
    harness = _Harness(await _screener(model, await _stores()))
    async with asyncio.TaskGroup() as group:
        harness.runner.attach(group)
        harness.run(1)
        with pytest.raises(ValueError, match="turn 1"):
            harness.run(1)
        harness.runner.cancel(1)
        await harness.runner.join(JOIN_MS)


async def test_active_while_running_and_join_is_bounded() -> None:
    """Fails if `active()` misses a running screening (so text mode thinks the call is idle)
    or `join` waits past its bound on a hung screening."""
    sdk = SdkDouble()
    sdk.delay_seconds = 5
    model = _anthropic_model(sdk, InMemoryCallStore())
    harness = _Harness(await _screener(model, await _stores()))
    async with asyncio.TaskGroup() as group:
        harness.runner.attach(group)
        harness.run(1)
        assert harness.runner.active()
        started = time.monotonic()
        with structlog.testing.capture_logs() as logs:
            await harness.runner.join(50)
        assert time.monotonic() - started < 0.5
        assert harness.runner.active()
        assert [r["event"] for r in logs] == ["screening_join_timed_out"]
        harness.runner.cancel(1)
        await harness.runner.join(JOIN_MS)
    assert not harness.runner.active()


async def test_cancel_of_unknown_turn_does_nothing() -> None:
    """Fails if cancelling a turn that isn't running (already reported) raises, which would
    break the abort path's CancelScreening for every running turn."""
    harness = _Harness(await _screener(FakeChatModel(), await _stores()))
    harness.runner.cancel(7)
    assert harness.events == []


class _TurnRecordingScreener:
    """Records the turn bound in the log context while it screens."""

    def __init__(self) -> None:
        self.bound_turns: list[object] = []

    async def screen(self, *args: object) -> ev.ScreeningCompleted:
        self.bound_turns.append(structlog.contextvars.get_contextvars().get("turn_index"))
        raise ScreenerError(ev.ScreenerStage.EXTRACT, "scripted")


async def test_screening_runs_with_its_turn_bound() -> None:
    """Fails if a screening runs without its turn bound in the log context, so its logs and
    LLM-call records can't be tied to the turn they screened."""
    screener = _TurnRecordingScreener()
    # the runner calls only screen(), which the double implements
    harness = _Harness(cast(Screener, screener))
    async with asyncio.TaskGroup() as group:
        harness.runner.attach(group)
        harness.run(4)
        await harness.runner.join(JOIN_MS)
    assert screener.bound_turns == [4]


@pytest.mark.parametrize("changed", [False, True])
async def test_early_screen_only_releases_matching_committed_turn(changed: bool) -> None:
    from collections.abc import Callable

    from receptionist.brain.one_model import OneModel
    from receptionist.core.models import Claims

    model = FakeChatModel(structured={ModelRole.SCREENER: [screened(name="Rahul")]})
    screener = await _screener(model, await _stores())
    started: list[tuple[TranscriptLine, ...]] = []
    sentence_calls: list[str] = []
    drafted = asyncio.Event()
    expected_speech = "How can I help?"

    class ScriptedScreener:
        one_model = OneModel()

        async def screen(
            self,
            turn_index: int,
            transcript: tuple[TranscriptLine, ...],
            file: CallerFile,
            confirmation: str | None,
            prior: Claims | None,
            on_sentence: Callable[[str], None] | None = None,
        ) -> ev.ScreeningCompleted:
            started.append(transcript)
            if on_sentence is not None:
                on_sentence(expected_speech)
            drafted.set()
            if changed and transcript == tuple(TURN):
                await asyncio.Event().wait()
            return await screener.screen(turn_index, transcript, file, confirmation, prior)

    harness = _Harness(cast(Screener, ScriptedScreener()))
    harness.runner.on_sentence = sentence_calls.append
    file = caller_file()
    committed = [TranscriptLine(Speaker.CALLER, "Rohan here", "en")] if changed else TURN
    async with asyncio.TaskGroup() as group:
        harness.runner.attach(group)
        harness.runner.prepare(1, tuple(TURN), file, None)
        await asyncio.wait_for(drafted.wait(), 1)
        assert harness.events == []
        assert sentence_calls == []
        harness.runner.run(1, committed, file)
        await harness.runner.join(JOIN_MS)
    assert started == ([tuple(TURN), tuple(committed)] if changed else [tuple(TURN)])
    assert sentence_calls == [expected_speech]
    assert isinstance(harness.events[0], ev.ScreeningCompleted)
    assert len(harness.events) == 1
