"""The speech supervisor: one task per utterance, exactly one end per utterance, filler,
first-token deadline and the stop order (runtime design §7.2)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from typing import cast

import anthropic
import pytest
import structlog

from receptionist.adapters.anthropic.chat_model import AnthropicChatModel
from receptionist.adapters.fakes.call_runtime import FakeSpeechOutput
from receptionist.adapters.fakes.storage import InMemoryCallStore
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.adapters.system_clock import SystemClock
from receptionist.brain.call import speech_supervisor
from receptionist.brain.call.speech_supervisor import SpeechSupervisor
from receptionist.brain.ports.models import (
    ModelError,
    ModelRefusal,
    ModelRole,
    TextRequest,
)
from receptionist.brain.ports.storage import Speaker
from receptionist.brain.responder import Responder
from receptionist.brain.transcript import TranscriptLine
from receptionist.core import directives
from receptionist.core.call import events as ev
from receptionist.core.call.commands import DirectiveSpeech, FixedSpeech, Speak
from receptionist.core.config import TimeoutConfig
from receptionist.core.fixed_lines import fixed_lines
from tests.adapters.sdk_double import SdkDouble
from tests.core.factories import OWNER, caller_file

TIMEOUTS = TimeoutConfig(
    responder_filler_ms=60,
    responder_first_token_deadline_ms=200,
    responder_stream_seconds=2,
    speech_stop_ms=50,
)
CALLER = [TranscriptLine(Speaker.CALLER, "Hi, is Asha there?", "en")]
FILLER = fixed_lines("en", OWNER).filler_for(1)  # a call's first late-first-token filler
ASK = Speak("u1", DirectiveSpeech(directives.learn_purpose(), False), None, "e0")

type Step = str | float | BaseException


class _ScriptedModel:
    """A ChatModel whose stream follows a script: text chunks, pauses (seconds) and errors."""

    def __init__(self, script: Sequence[Step]) -> None:
        self.script = list(script)
        self.requests: list[TextRequest] = []
        self.closed = False

    async def stream_text(self, request: TextRequest) -> AsyncIterator[str]:
        self.requests.append(request)
        try:
            for step in self.script:
                if isinstance(step, BaseException):
                    raise step
                if isinstance(step, float):
                    await asyncio.sleep(step)
                else:
                    yield step
        finally:
            self.closed = True


class _Harness:
    def __init__(self, model: object, speech: object | None = None) -> None:
        self.events: list[ev.Event] = []
        self.speech = speech if speech is not None else FakeSpeechOutput()
        self.clock = SystemClock()
        responder = Responder(model, RecordingTracer())  # type: ignore[arg-type]  # scripted ChatModel double
        self.supervisor = SpeechSupervisor(
            self.speech,  # type: ignore[arg-type]  # speech doubles implement SpeechOutput
            responder,
            self.events.append,
            self.clock,
            TIMEOUTS,
        )

    def start(self, command: Speak = ASK, cause_offset_seconds: float = 0.0) -> None:
        cause_at = self.clock.monotonic_seconds() - cause_offset_seconds
        self.supervisor.start(command, caller_file(), CALLER, "en", cause_at)

    def ends(self, utterance_id: str = "u1") -> list[ev.UtteranceEnded]:
        return [
            e
            for e in self.events
            if isinstance(e, ev.UtteranceEnded) and e.utterance_id == utterance_id
        ]

    async def until_spoken(self, count: int) -> None:
        for _ in range(200):
            if len(self.speech.spoken) >= count:  # type: ignore[attr-defined]  # speech doubles record what they played
                return
            await asyncio.sleep(0.005)
        raise AssertionError(f"fewer than {count} sentences were spoken")


async def _run(harness: _Harness, stop_after_sentences: int | None = None) -> None:
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.start()
        if stop_after_sentences is not None:
            await harness.until_spoken(stop_after_sentences)
            harness.supervisor.stop("u1")
        await harness.supervisor.join(2000)


CASES = {
    "finish": (["Who is ", "calling?"], None, ev.Finished("Who is calling?")),
    "stop": (
        ["Hello there. ", 5.0, "Who is calling?"],
        1,
        ev.Interrupted("Hello there."),
    ),
    "responder_error_before_token": (
        [ModelError("down")],
        None,
        ev.Failed(ev.ResponderFailure(ev.ResponderStage.MODEL_ERROR), ""),
    ),
    "responder_error_mid_stream": (
        ["Hello there. ", ModelError("broke")],
        None,
        ev.Failed(ev.ResponderFailure(ev.ResponderStage.STREAM), "Hello there."),
    ),
    "refusal": (
        [ModelRefusal("no")],
        None,
        ev.Failed(ev.ResponderFailure(ev.ResponderStage.REFUSAL), ""),
    ),
    "first_token_deadline": (
        [10.0],
        None,
        ev.Failed(ev.ResponderFailure(ev.ResponderStage.FIRST_TOKEN), FILLER),
    ),
}


@pytest.mark.parametrize(("script", "stop_after", "reason"), CASES.values(), ids=CASES.keys())
async def test_every_utterance_reports_exactly_one_end(script, stop_after, reason) -> None:  # type: ignore[no-untyped-def]  # parametrised
    """Fails if any way an utterance can end reports no end (the floor waits forever) or two
    ends (the floor acts twice), or reports the wrong reason or the wrong heard text."""
    harness = _Harness(_ScriptedModel(script))
    await _run(harness, stop_after)
    assert [e.reason for e in harness.ends()] == [reason]
    assert not harness.supervisor.active()


async def test_tts_error_reports_failed_with_what_was_heard() -> None:
    """Fails if a TTS failure is reported as finished, or loses the sentences that did play."""
    speech = FakeSpeechOutput(fail_times=0)
    harness = _Harness(_ScriptedModel(["Hello there. ", "Who is calling?"]), speech)
    original = speech.speak

    async def fail_second(utterance_id: str, sentence: str) -> None:
        if speech.spoken:
            raise ConnectionError("tts down")
        await original(utterance_id, sentence)

    speech.speak = fail_second  # type: ignore[method-assign]  # inject a TTS failure on the second sentence
    await _run(harness)
    assert [e.reason for e in harness.ends()] == [
        ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), "Hello there.")
    ]


async def test_stop_closes_stream_after_pending_chunk() -> None:
    """Fails if stopping while the first chunk is pending closes the stream under it
    ("asynchronous generator is already running"), leaves the stream open, or stores the
    LLM row as anything but `cancelled` with the tokens used so far (M12, D12)."""
    sdk = SdkDouble()
    sdk.delay_seconds = 5
    calls = InMemoryCallStore()
    model = AnthropicChatModel(
        cast(anthropic.AsyncAnthropic, sdk), {role: "claude-haiku-5-5" for role in ModelRole}, calls
    )
    harness = _Harness(model)
    with structlog.testing.capture_logs() as logs:
        async with asyncio.TaskGroup() as group:
            harness.supervisor.attach(group)
            harness.start()
            await asyncio.sleep(0.02)
            harness.supervisor.stop("u1")
            await harness.supervisor.join(2000)
    await model.flush()
    assert [r for r in logs if r["event"] == "responder_close_failed"] == []
    assert [e.reason for e in harness.ends()] == [ev.Interrupted("")]
    assert sdk.streams_closed == 1
    [record] = await calls.unattached_llm_calls(10)
    assert record.result == "cancelled"
    assert record.tokens_in > 0


async def test_first_token_deadline_record_is_timeout() -> None:
    """Fails if the supervisor's first-token deadline reaches the model adapter as a plain
    cancel, so the LLM row says `cancelled` instead of `timeout` (design §7.6)."""
    sdk = SdkDouble()
    sdk.delay_seconds = 5
    calls = InMemoryCallStore()
    model = AnthropicChatModel(
        cast(anthropic.AsyncAnthropic, sdk), {role: "claude-haiku-5-5" for role in ModelRole}, calls
    )
    harness = _Harness(model)
    await _run(harness)
    await model.flush()
    assert [e.reason for e in harness.ends()] == [
        ev.Failed(ev.ResponderFailure(ev.ResponderStage.FIRST_TOKEN), FILLER)
    ]
    [record] = await calls.unattached_llm_calls(10)
    assert record.result == "timeout"


async def test_hangup_during_hung_stop() -> None:
    """Fails if a hung `speech.stop()` (review focus 2) delays or duplicates the utterance's
    end, or an exception escapes the task group, so the call can't finish ending."""
    speech = FakeSpeechOutput(method_modes={"stop": "hang"})
    harness = _Harness(_ScriptedModel(["Hello there. ", 5.0, "More."]), speech)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.start()
        await harness.until_spoken(1)
        started = time.monotonic()
        harness.supervisor.stop("u1")
        harness.supervisor.stop("u1")
        await harness.supervisor.join(2000)
        elapsed_ms = (time.monotonic() - started) * 1000
    assert [e.reason for e in harness.ends()] == [ev.Interrupted("Hello there.")]
    assert elapsed_ms < TIMEOUTS.speech_stop_ms + 100
    assert speech.calls.count("stop") == 1


async def test_executor_bug_becomes_failure_event() -> None:
    """Fails if an unexpected exception in speech output escapes the utterance task, which
    would cancel its sibling tasks in the call's task group."""
    speech = FakeSpeechOutput()

    async def broken(utterance_id: str, sentence: str) -> None:
        raise RuntimeError("bug in the TTS adapter")

    speech.speak = broken  # type: ignore[method-assign]  # inject a bug-shaped failure
    harness = _Harness(_ScriptedModel(["Hello."]), speech)
    sibling_finished = asyncio.Event()

    async def sibling() -> None:
        await asyncio.sleep(0.05)
        sibling_finished.set()

    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        group.create_task(sibling())
        harness.start()
        await harness.supervisor.join(2000)
    assert sibling_finished.is_set()
    assert [e.reason for e in harness.ends()] == [
        ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), "")
    ]


async def test_first_audio_measured_from_cause() -> None:
    """Fails if first-audio latency is measured from when speech started instead of from the
    event that caused the line, hiding the time spent before the supervisor (N9)."""
    harness = _Harness(_ScriptedModel(["Hello."]))
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.start(cause_offset_seconds=0.3)
        await harness.supervisor.join(2000)
    [started] = [e for e in harness.events if isinstance(e, ev.UtteranceStarted)]
    assert started.utterance_id == "u1"
    assert started.first_audio_ms >= 300
    assert harness.events.index(started) < harness.events.index(harness.ends()[0])


async def test_prefix_spoken_first_and_counted_as_heard() -> None:
    """Fails if the AI disclosure isn't spoken before the line, or is missing from the heard
    text, so the floor never marks the disclosure heard (M8)."""
    command = Speak("u1", FixedSpeech("Who is calling? Thanks."), "I'm an AI assistant.", "e0")
    harness = _Harness(_ScriptedModel([]))
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.start(
            command, caller_file(), CALLER, "en", harness.clock.monotonic_seconds()
        )
        await harness.supervisor.join(2000)
    assert harness.speech.sentences() == [  # type: ignore[attr-defined]  # FakeSpeechOutput
        "I'm an AI assistant.",
        "Who is calling?",
        "Thanks.",
    ]
    assert [e.reason for e in harness.ends()] == [
        ev.Finished("I'm an AI assistant. Who is calling? Thanks.")
    ]


async def test_filler_spoken_while_first_token_is_late() -> None:
    """Fails if a slow first token leaves the caller in silence past the filler budget, or
    the filler is left out of the heard text."""
    harness = _Harness(_ScriptedModel([0.12, "Who is calling?"]))
    await _run(harness)
    assert harness.speech.sentences() == [FILLER, "Who is calling?"]  # type: ignore[attr-defined]  # FakeSpeechOutput
    assert [e.reason for e in harness.ends()] == [ev.Finished(f"{FILLER} Who is calling?")]


async def test_late_first_tokens_in_one_call_rotate_the_filler() -> None:
    """Fails if every late Responder line in a call is preceded by the same filler, so the
    caller hears one phrase ("One moment.") on every slow turn."""
    harness = _Harness(_ScriptedModel([0.12, "Who is calling?"]))
    await _run(harness)
    await _run(harness)
    second_filler = fixed_lines("en", OWNER).filler_for(2)
    assert second_filler != FILLER
    assert harness.speech.sentences() == [  # type: ignore[attr-defined]  # FakeSpeechOutput
        FILLER,
        "Who is calling?",
        second_filler,
        "Who is calling?",
    ]


async def test_stream_time_limit_keeps_what_was_spoken() -> None:
    """Fails if a reply that runs past responder_stream_seconds is reported as failed (the
    floor would retry a line the caller already heard), instead of finished at the last
    sentence spoken."""
    timeouts = TimeoutConfig(responder_stream_seconds=0.1, speech_stop_ms=50)
    harness = _Harness(_ScriptedModel(["Hello there. ", 5.0, "More."]))
    harness.supervisor = SpeechSupervisor(
        harness.speech,  # type: ignore[arg-type]  # FakeSpeechOutput
        Responder(_ScriptedModel(["Hello there. ", 5.0, "More."]), RecordingTracer()),  # type: ignore[arg-type]  # scripted ChatModel double
        harness.events.append,
        harness.clock,
        timeouts,
    )
    await _run(harness)
    assert [e.reason for e in harness.ends()] == [ev.Finished("Hello there.")]


async def test_stop_is_idempotent_and_ignores_unknown_ids() -> None:
    """Fails if a second stop, or a stop for an utterance that already ended, raises or
    reports a second end."""
    harness = _Harness(_ScriptedModel(["Hello."]))
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.start()
        await harness.supervisor.join(2000)
        harness.supervisor.stop("u1")
        harness.supervisor.stop("never-started")
    assert len(harness.ends()) == 1


async def test_start_before_attach_fails_loudly() -> None:
    """Fails if an utterance can start with no task group, so its task is never joined or
    cancelled at the end of the call."""
    harness = _Harness(_ScriptedModel(["Hello."]))
    with pytest.raises(RuntimeError, match="attach"):
        harness.start()


async def test_duplicate_utterance_id_fails_loudly() -> None:
    """Fails if a second Speak with a running utterance's id is accepted, which would report
    two ends for one id."""
    harness = _Harness(_ScriptedModel(["Hello there. ", 5.0, "More."]))
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.start()
        with pytest.raises(ValueError, match="u1"):
            harness.start()
        harness.supervisor.stop("u1")
        await harness.supervisor.join(2000)


async def test_join_is_bounded() -> None:
    """Fails if join() waits on a stuck utterance past its bound, so close() hangs."""
    speech = FakeSpeechOutput("hang")
    harness = _Harness(_ScriptedModel(["Hello."]), speech)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.start()
        started = time.monotonic()
        await harness.supervisor.join(50)
        elapsed_ms = (time.monotonic() - started) * 1000
        assert harness.supervisor.active()
        harness.supervisor.stop("u1")
        await harness.supervisor.join(2000)
    assert elapsed_ms < 150


class _SlowStop(FakeSpeechOutput):
    async def stop(self) -> None:
        self.calls.append("stop")
        await asyncio.sleep(0.03)  # within speech_stop_ms
        self.stops += 1


async def test_second_stop_while_stopping_does_not_cut_the_stop_short() -> None:
    """Fails if a second stop (the floor and a hang-up both stopping the line) cancels the
    first stop's cleanup, so playback is never actually stopped."""
    speech = _SlowStop()
    harness = _Harness(_ScriptedModel(["Hello there. ", 5.0, "More."]), speech)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.start()
        await harness.until_spoken(1)
        harness.supervisor.stop("u1")
        await asyncio.sleep(0.01)  # the first stop is now inside speech.stop()
        harness.supervisor.stop("u1")
        await harness.supervisor.join(2000)
    assert speech.stops == 1
    assert [e.reason for e in harness.ends()] == [ev.Interrupted("Hello there.")]


async def test_stop_right_after_start_still_reports_one_end() -> None:
    """Fails if a stop that lands before the utterance's task has run (a Speak followed at
    once by caller speech or a hang-up) loses the end, so the floor waits forever on a line
    that never played (rt-8 review, Critical 1)."""
    harness = _Harness(_ScriptedModel(["Hello."]))
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.start()
        harness.supervisor.stop("u1")
        await asyncio.sleep(0.05)
    assert [e.reason for e in harness.ends()] == [ev.Interrupted("")]
    assert not harness.supervisor.active()
    assert harness.speech.spoken == []  # type: ignore[attr-defined]  # FakeSpeechOutput


async def test_group_shutdown_reports_one_end_with_what_was_heard() -> None:
    """Fails if an utterance cancelled from outside (the call's task group closing after a
    sibling failed) reports no end, two ends, or loses what the caller heard."""
    harness = _Harness(_ScriptedModel(["Hello there. ", 5.0, "More."]))

    async def failing_sibling() -> None:
        await harness.until_spoken(1)
        raise ConnectionError("sibling failed")

    with pytest.raises(ExceptionGroup):
        async with asyncio.TaskGroup() as group:
            harness.supervisor.attach(group)
            harness.start()
            task = harness.supervisor._tasks["u1"]  # type: ignore[attr-defined]  # observe the task's own end
            group.create_task(failing_sibling())
    assert [e.reason for e in harness.ends()] == [ev.Interrupted("Hello there.")]
    assert not harness.supervisor.active()
    assert task.cancelled()  # the group's cancellation isn't swallowed


async def test_settled_chunk_error_is_logged() -> None:
    """Fails if a Responder error held by a pending chunk that is settled during a stop is
    swallowed without a trace (rt-8 review, Minor 6)."""
    failed: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()
    failed.set_exception(ModelError("broke"))
    with structlog.testing.capture_logs() as logs:
        await speech_supervisor._settle(failed)
    [record] = [r for r in logs if r["event"] == "responder_failed"]
    assert record["error_type"] == "ModelError"


def _request(**changes):
    """The value the next directive Speak carries."""
    from dataclasses import replace

    from receptionist.brain.call.speech_supervisor import ResponderInput

    return replace(
        ResponderInput(
            caller_file().snapshot_version, tuple(CALLER), ASK.content.directive, False, "en"
        ),
        **changes,
    )


async def test_exact_match_plays_prepared_without_second_call() -> None:
    """Fails if a matching Speak restarts the model or waits through its first-token delay."""
    model = _ScriptedModel([0.3, "Prepared reply."])
    harness = _Harness(model)
    # Long enough for this test's deliberately slow first token, without filler.
    harness.supervisor._timeouts = TimeoutConfig(responder_filler_ms=500)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.prepare(_request(), caller_file())
        await asyncio.sleep(0.35)
        assert harness.speech.spoken == []
        started_at = time.monotonic()
        harness.start()
        await harness.supervisor.join(2000)
        assert time.monotonic() - started_at < 0.2
    assert len(model.requests) == 1
    assert harness.speech.sentences() == ["Prepared reply."]
    assert (harness.supervisor.speculative_hits, harness.supervisor.speculative_misses) == (1, 0)

    baseline = _Harness(_ScriptedModel([0.3, "Prepared reply."]))
    baseline.supervisor._timeouts = TimeoutConfig(responder_filler_ms=500)
    await _run(baseline)
    [prepared_start] = [e for e in harness.events if isinstance(e, ev.UtteranceStarted)]
    [baseline_start] = [e for e in baseline.events if isinstance(e, ev.UtteranceStarted)]
    assert baseline_start.first_audio_ms >= 300
    assert prepared_start.first_audio_ms + 150 < baseline_start.first_audio_ms


@pytest.mark.parametrize("difference", ["transcript", "directive", "language", "version", "final"])
async def test_prepared_reply_discarded_on_input_difference(difference) -> None:
    """Fails if any changed input can play old text or leak an unclosed, unlogged stream."""
    sdk = SdkDouble()
    sdk.delay_seconds = 0.1
    calls = InMemoryCallStore()
    model = AnthropicChatModel(
        # SdkDouble supplies the exercised SDK surface, but does not inherit
        # the concrete AsyncAnthropic client type required by the adapter.
        cast(anthropic.AsyncAnthropic, sdk),
        {role: "claude-haiku-5-5" for role in ModelRole},
        calls,
    )
    harness = _Harness(model)
    changes = {
        "transcript": {"transcript": (TranscriptLine(Speaker.CALLER, "More words", "en"),)},
        "directive": {"directive": directives.learn_identity()},
        "language": {"language": "hi"},
        "version": {"caller_file_version": "other-snapshot"},
        "final": {"is_final_line": True},
    }[difference]
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        sdk.stream_chunks = ["Stale speculative words."]
        harness.supervisor.prepare(_request(**changes), caller_file())
        await asyncio.sleep(0.02)
        sdk.stream_chunks = ["Fresh reply."]
        harness.start()
        await harness.supervisor.join(2000)
    await model.flush()
    assert sdk.streams_closed == 2
    records = await calls.unattached_llm_calls(10)
    assert sorted(record.result for record in records) == ["cancelled", "ok"]
    assert next(record for record in records if record.result == "cancelled").tokens_in > 0
    assert "Stale speculative words." not in harness.speech.sentences()
    assert harness.speech.sentences() == [FILLER, "Fresh reply."]
    assert (harness.supervisor.speculative_hits, harness.supervisor.speculative_misses) == (0, 1)


async def test_nothing_prepared_plays_without_speak() -> None:
    """Fails if preparation speaks, emits utterance events, or survives call shutdown."""
    model = _ScriptedModel(["Unheard words.", 5.0])
    harness = _Harness(model)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.prepare(_request(), caller_file())
        await asyncio.sleep(0.02)
        harness.supervisor.stop_all()
        await harness.supervisor.join(1000)
    assert model.closed
    assert harness.speech.spoken == []
    assert harness.events == []


async def test_new_prepare_cancels_previous_stream() -> None:
    """Fails if repeated final transcripts leave multiple speculative streams alive."""
    model = _ScriptedModel([5.0, "Unheard."])
    harness = _Harness(model)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.prepare(_request(), caller_file())
        await asyncio.sleep(0.01)
        harness.supervisor.prepare(_request(language="hi"), caller_file())
        await asyncio.sleep(0.01)
        harness.supervisor.stop_all()
        await harness.supervisor.join(1000)
    assert len(model.requests) == 2
    assert model.closed
    assert harness.events == []


async def test_prepared_buffer_continues_same_live_stream() -> None:
    """Fails if claiming a buffer truncates the stream or calls the model twice."""
    model = _ScriptedModel(["First sentence. ", 0.1, "Second sentence."])
    harness = _Harness(model)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.prepare(_request(), caller_file())
        await asyncio.sleep(0.02)
        harness.start()
        await harness.until_spoken(1)
        assert not model.closed
        await harness.supervisor.join(2000)
    assert len(model.requests) == 1
    assert harness.speech.sentences() == ["First sentence.", "Second sentence."]
    assert [event.reason for event in harness.ends()] == [
        ev.Finished("First sentence. Second sentence.")
    ]


@pytest.mark.parametrize(
    "script,reason",
    [
        ([ModelError("down")], ev.Failed(ev.ResponderFailure(ev.ResponderStage.MODEL_ERROR), "")),
        ([ModelRefusal("no")], ev.Failed(ev.ResponderFailure(ev.ResponderStage.REFUSAL), "")),
        (
            ["Hello. ", ModelError("down")],
            ev.Failed(ev.ResponderFailure(ev.ResponderStage.STREAM), "Hello."),
        ),
    ],
)
async def test_prepared_failure_reports_one_end(script, reason) -> None:
    """Fails if a background model failure escapes its task or loses the floor's fallback signal."""
    harness = _Harness(_ScriptedModel(script))
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.prepare(_request(), caller_file())
        await asyncio.sleep(0.01)
        harness.start()
        await harness.supervisor.join(2000)
    assert [event.reason for event in harness.ends()] == [reason]


async def test_speculation_first_token_deadline_is_bounded_and_logged() -> None:
    """Fails if unused preparation runs forever or records a deadline as cancellation."""
    sdk = SdkDouble()
    sdk.delay_seconds = 5
    calls = InMemoryCallStore()
    model = AnthropicChatModel(
        # SdkDouble supplies the exercised SDK surface, but does not inherit
        # the concrete AsyncAnthropic client type required by the adapter.
        cast(anthropic.AsyncAnthropic, sdk),
        {role: "claude-haiku-5-5" for role in ModelRole},
        calls,
    )
    harness = _Harness(model)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.prepare(_request(), caller_file())
        await harness.supervisor.join(1000)
        assert harness.events == []
        harness.start()
        await harness.supervisor.join(1000)
    await model.flush()
    [record] = await calls.unattached_llm_calls(10)
    assert record.result == "timeout"
    assert sdk.streams_closed == 1
    assert [event.reason for event in harness.ends()] == [
        ev.Failed(ev.ResponderFailure(ev.ResponderStage.FIRST_TOKEN), "")
    ]


async def test_stop_immediately_after_claim_closes_prepared_stream() -> None:
    """Fails if a Speak cancelled before its first task step leaks its claimed producer."""
    model = _ScriptedModel([5.0, "Unheard."])
    harness = _Harness(model)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.prepare(_request(), caller_file())
        await asyncio.sleep(0.01)
        harness.start()
        harness.supervisor.stop("u1")
        await harness.supervisor.join(1000)
    assert model.closed
    assert harness.speech.spoken == []
    assert [event.reason for event in harness.ends()] == [ev.Interrupted("")]


async def test_prepared_stream_timeout_omits_incomplete_sentence() -> None:
    """Fails if a timed-out buffer flushes words that the live streaming path discards."""
    model = _ScriptedModel(["Complete sentence. Unfinished", 5.0])
    harness = _Harness(model)
    harness.supervisor._timeouts = TimeoutConfig(responder_stream_seconds=0.05)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.prepare(_request(), caller_file())
        await asyncio.sleep(0.1)
        harness.start()
        await harness.supervisor.join(1000)
    assert model.closed
    assert harness.speech.sentences() == ["Complete sentence."]
    assert [event.reason for event in harness.ends()] == [ev.Finished("Complete sentence.")]


async def test_fixed_speak_discards_speculation_and_keeps_disclosure_first() -> None:
    """Fails if a fixed fallback plays speculative text or bypasses the disclosure prefix."""
    model = _ScriptedModel([5.0, "Never played."])
    harness = _Harness(model)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.prepare(_request(), caller_file())
        await asyncio.sleep(0.01)
        harness.start(Speak("u1", FixedSpeech("Fixed line."), "I'm an AI assistant.", "e0"))
        await harness.supervisor.join(1000)
    assert model.closed
    assert harness.speech.sentences() == ["I'm an AI assistant.", "Fixed line."]


async def test_prepare_before_attach_names_missing_group() -> None:
    """Fails if preparation without an attached task group silently drops work."""
    harness = _Harness(_ScriptedModel([]))
    with pytest.raises(RuntimeError, match=r"attach\(\).*prepare\(\)"):
        harness.supervisor.prepare(_request(), caller_file())


async def test_discard_after_first_chunk_records_cancelled_with_usage() -> None:
    """Fails if a fast one-chunk speculation is logged ok before any Speak authorizes it."""
    sdk = SdkDouble()
    sdk.stream_chunks = ["Never authorized."]
    calls = InMemoryCallStore()
    model = AnthropicChatModel(
        # SdkDouble supplies the exercised SDK surface, but does not inherit
        # the concrete AsyncAnthropic client type required by the adapter.
        cast(anthropic.AsyncAnthropic, sdk),
        {role: "claude-haiku-5-5" for role in ModelRole},
        calls,
    )
    harness = _Harness(model)
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.supervisor.prepare(_request(), caller_file())
        await asyncio.sleep(0.02)
        harness.supervisor.stop_all()
        await harness.supervisor.join(1000)
    await model.flush()
    [record] = await calls.unattached_llm_calls(10)
    assert record.result == "cancelled"
    assert record.tokens_in == 100
    assert record.tokens_out == 1
    assert sdk.streams_closed == 1
    assert harness.speech.spoken == []


async def test_speech_failure_log_names_utterance_and_error_message() -> None:
    """Fails if a playback failure is logged with only its type, so an ERROR end can't be
    diagnosed afterwards (review I3), or if adding the detail changes the reported end."""
    speech = FakeSpeechOutput(fail_times=0)

    async def fail(utterance_id: str, sentence: str) -> None:
        raise ConnectionError("tts down: socket closed")

    speech.speak = fail  # type: ignore[method-assign]  # inject a TTS failure
    harness = _Harness(_ScriptedModel(["Hello there."]), speech)
    with structlog.testing.capture_logs() as logs:
        await _run(harness)
    [record] = [r for r in logs if r["event"] == "speech_failed"]
    assert record["error_type"] == "ConnectionError"
    assert record["error_message"] == "tts down: socket closed"
    assert record["utterance_id"] == "u1"
    assert [e.reason for e in harness.ends()] == [
        ev.Failed(ev.TtsFailure(ev.TtsFailureKind.ERROR), "")
    ]


async def _speak_with(directive: object, script: Sequence[Step]) -> list[str]:
    from receptionist.core.directive import Directive

    assert isinstance(directive, Directive)
    harness = _Harness(_ScriptedModel(script))
    command = Speak("u1", DirectiveSpeech(directive, is_final_line=True), None, "e1")
    async with asyncio.TaskGroup() as group:
        harness.supervisor.attach(group)
        harness.start(command)
        await harness.supervisor.join(2000)
    return [text for _, text in harness.speech.spoken]  # type: ignore[attr-defined]  # (utterance id, text) pairs


async def test_guard_replaces_a_callback_promise_with_the_fixed_line() -> None:
    """Fails if a Responder sentence promising a call back ("she'll call you back") is spoken
    on a closing line whose contract allows no such promise (live evals, 2026-11-18)."""
    from receptionist.core import directives
    from receptionist.core.fixed_lines import fixed_lines

    spoken = await _speak_with(
        directives.close_call(), ["Thanks for waiting. ", "She'll call you back soon. ", "Bye!"]
    )
    template = fixed_lines("en", caller_file().owner).for_goal(
        directives.close_call().goal, is_final_line=True
    )
    assert not any("call you back" in s for s in spoken)
    assert spoken[0] == "Thanks for waiting."
    assert " ".join(spoken[1:]) == template  # the fixed line, then nothing more


async def test_guard_blocks_a_name_question_the_contract_forbids() -> None:
    """Fails if a closing line may ask "what's your name?" (the decision didn't allow it)."""
    from receptionist.core import directives

    spoken = await _speak_with(
        directives.close_call(), ["I can't connect you on this call. ", "What's your name?"]
    )
    assert "What's your name?" not in spoken


async def test_guard_lets_an_allowed_name_question_through() -> None:
    """Fails if the guard blocks a name question on a goal whose contract asks for it."""
    from receptionist.core import directives

    spoken = await _speak_with(directives.learn_identity(), ["Could I have your full name?"])
    assert spoken == ["Could I have your full name?"]


async def test_authorized_model_generation_overlaps_disclosure_without_speaking_early() -> None:
    """Fails if disclosure serializes model generation or model text plays before disclosure."""
    model = _ScriptedModel(["Who is ", "calling?"])
    prefix_started = asyncio.Event()
    release_prefix = asyncio.Event()

    class Speech(FakeSpeechOutput):
        async def speak(self, utterance_id: str, sentence: str) -> None:
            if sentence == "I'm an AI assistant.":
                prefix_started.set()
                await release_prefix.wait()
            await super().speak(utterance_id, sentence)

    speech = Speech()
    h = _Harness(model, speech)
    async with asyncio.TaskGroup() as group:
        h.supervisor.attach(group)
        h.start(Speak("u1", ASK.content, "I'm an AI assistant.", "e0"))
        await asyncio.wait_for(prefix_started.wait(), 1)
        for _ in range(50):
            if model.closed:
                break
            await asyncio.sleep(0)
        assert model.closed, "authorized model must finish while disclosure is still playing"
        assert speech.sentences() == []
        release_prefix.set()
        await h.supervisor.join(1000)
    assert speech.sentences() == ["I'm an AI assistant.", "Who is calling?"]
    assert len(model.requests) == 1


async def test_authorized_stream_continues_while_first_sentence_plays() -> None:
    """Fails if TTS playback stalls model generation for subsequent sentences."""
    model = _ScriptedModel(["Hello there. ", "Who is calling?"])
    playing = asyncio.Event()
    release = asyncio.Event()

    class Speech(FakeSpeechOutput):
        async def speak(self, utterance_id: str, sentence: str) -> None:
            if sentence == "Hello there.":
                playing.set()
                await release.wait()
            await super().speak(utterance_id, sentence)

    speech = Speech()
    h = _Harness(model, speech)
    async with asyncio.TaskGroup() as group:
        h.supervisor.attach(group)
        h.start()
        await asyncio.wait_for(playing.wait(), 1)
        for _ in range(50):
            if model.closed:
                break
            await asyncio.sleep(0)
        assert model.closed
        release.set()
        await h.supervisor.join(1000)
    assert speech.sentences() == ["Hello there.", "Who is calling?"]


async def test_stop_cancels_a_full_authorized_buffer() -> None:
    """Fails if backpressure leaves a producer running after barge-in or call shutdown."""
    model = _ScriptedModel(["word "] * 300)
    playing = asyncio.Event()

    class Speech(FakeSpeechOutput):
        async def speak(self, utterance_id: str, sentence: str) -> None:
            playing.set()
            await asyncio.Event().wait()

    h = _Harness(model, Speech())
    async with asyncio.TaskGroup() as group:
        h.supervisor.attach(group)
        h.start(Speak("u1", ASK.content, "I'm an AI assistant.", "e0"))
        await asyncio.wait_for(playing.wait(), 1)
        for _ in range(100):
            await asyncio.sleep(0)
        assert not model.closed  # bounded producer is blocked while disclosure plays
        h.supervisor.stop("u1")
        await h.supervisor.join(1000)
    assert model.closed
    assert [event.reason for event in h.ends()] == [ev.Interrupted("")]
