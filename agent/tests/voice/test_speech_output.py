"""Real LiveKit playout through the runtime's speech supervisor, without vendors."""

import asyncio
import time
from dataclasses import replace

import pytest

from receptionist.adapters.asyncio_timers import AsyncioCallTimers
from receptionist.adapters.fakes.models import FakeChatModel
from receptionist.adapters.fakes.tracing import RecordingTracer
from receptionist.adapters.system_clock import SystemClock
from receptionist.brain.call.actor import CallActor
from receptionist.brain.call.speech_supervisor import SpeechSupervisor
from receptionist.brain.responder import Responder
from receptionist.core.call.commands import FixedSpeech, Speak, StartTimer, StopSpeaking
from receptionist.core.call.events import (
    CallerHungUp,
    Event,
    Failed,
    Finished,
    Interrupted,
    TimerFired,
    TimerName,
    TtsFailure,
    TtsFailureKind,
    UtteranceEnded,
)
from receptionist.core.call.state import Phase
from receptionist.core.config import TimeoutConfig
from receptionist.core.event_codec import decode_event
from receptionist.core.models import EndedBy, Resolution
from receptionist.voice.speech_output import LiveKitSpeechOutput, SpeechPlaybackError
from tests.brain.call.test_actor import UNKNOWN, harness, record_dispatch
from tests.core.factories import CONFIG
from tests.voice.fake_plugins import CallerScript
from tests.voice.session_harness import SessionHarness, running_session


def output(h: SessionHarness) -> LiveKitSpeechOutput:
    return LiveKitSpeechOutput(h.session)


def supervisor(speech: LiveKitSpeechOutput, events: list[Event]) -> SpeechSupervisor:
    return SpeechSupervisor(
        speech,
        Responder(FakeChatModel(), RecordingTracer()),
        events.append,
        SystemClock(),
        TimeoutConfig(),
    )


def ends(events: list[Event]) -> list[UtteranceEnded]:
    return [event for event in events if isinstance(event, UtteranceEnded)]


async def test_speak_returns_after_playout() -> None:
    """Fails if synthesized/buffered audio counts as heard before speaker playout ends."""
    async with running_session(CallerScript([])) as h:
        task = asyncio.create_task(output(h).speak("u1", "Hello Rahul."))
        await h.wait_until(
            lambda: h.audio_out.playback_starts == 1, timeout_seconds=2, what="first audio"
        )
        assert not task.done()
        await asyncio.wait_for(task, 2)
        assert len(h.audio_out.segments) == 1
        assert not h.audio_out.segments[0].interrupted
        assert h.audio_out.segments[0].position_seconds >= 0.2


async def test_tts_receives_text_unchanged() -> None:
    """Fails if the text reaching TTS differs from the supervisor's written form."""
    events: list[Event] = []
    async with running_session(CallerScript([]), seconds_per_char=0.002) as h:
        speech = supervisor(output(h), events)
        async with asyncio.TaskGroup() as group:
            speech.attach(group)
            speech.start(
                Speak("u1", FixedSpeech("Hello Rahul."), None, "e0"),
                None,
                (),
                "en",
                time.monotonic(),
            )
            await speech.join(2000)
        assert [event.reason for event in ends(events)] == [Finished("Hello Rahul.")]
        assert h.tts.synthesized == ["Hello Rahul."]


async def test_stop_interrupts_and_supervisor_reports_interrupted() -> None:
    """Fails if barge-in preserves a partly heard second sentence or loses the first."""
    events: list[Event] = []
    async with running_session(CallerScript([])) as h:
        adapter = output(h)
        speech = supervisor(adapter, events)
        async with asyncio.TaskGroup() as group:
            speech.attach(group)
            speech.start(
                Speak("u1", FixedSpeech("Hello Rahul. Please leave a message."), None, "e0"),
                None,
                (),
                "en",
                time.monotonic(),
            )
            await h.wait_until(
                lambda: h.audio_out.playback_starts == 2, timeout_seconds=3, what="second sentence"
            )
            speech.stop("u1")
            await speech.join(2000)
        assert [event.reason for event in ends(events)] == [Interrupted("Hello Rahul.")]
        assert h.audio_out.segments[-1].interrupted
        frame_count = len(h.audio_out.frames)
        await adapter.stop()
        await adapter.stop()
        await asyncio.sleep(0.04)
        assert len(h.audio_out.frames) == frame_count
        # A stopped handle must not poison the next utterance.
        await adapter.speak("u2", "Bye.")
        assert not h.audio_out.segments[-1].interrupted


async def test_say_is_uninterruptible_and_not_in_chat_ctx() -> None:
    """Fails if LiveKit can cut our line, store it, or transform plain text."""
    async with running_session(CallerScript([]), seconds_per_char=0.002) as h:
        await output(h).speak("u1", "Rahul **hello** 🙂.")
        assert h.tts.synthesized == ["Rahul **hello** 🙂."]
        assert [e.speech_handle.allow_interruptions for e in h.speeches_created] == [False]
        assert not [
            item
            for item in h.session.history.items
            if item.type == "message" and item.role == "assistant"
        ]


async def test_tts_error_raises_and_becomes_tts_failure() -> None:
    """Fails if LiveKit's swallowed TTS exception is reported as a heard sentence."""
    events: list[Event] = []
    async with running_session(CallerScript([])) as h:
        h.tts.mode = "fail"
        adapter = output(h)
        with pytest.raises(SpeechPlaybackError, match="u-direct"):
            await adapter.speak("u-direct", "Hello.")
        speech = supervisor(adapter, events)
        async with asyncio.TaskGroup() as group:
            speech.attach(group)
            speech.start(
                Speak("u1", FixedSpeech("Hello Rahul."), None, "e0"),
                None,
                (),
                "en",
                time.monotonic(),
            )
            await speech.join(2000)
        assert [event.reason for event in ends(events)] == [
            Failed(TtsFailure(TtsFailureKind.ERROR), "")
        ]
        assert h.audio_out.frames == []


async def test_external_interruption_raises_naming_utterance() -> None:
    """Fails if an interruption outside our stop() counts a partial sentence as heard."""
    async with running_session(CallerScript([])) as h:
        task = asyncio.create_task(output(h).speak("u-external", "Please leave a message."))
        await h.wait_until(
            lambda: h.audio_out.playback_starts == 1, timeout_seconds=2, what="first audio"
        )
        h.speeches_created[-1].speech_handle.interrupt(force=True)
        with pytest.raises(SpeechPlaybackError, match="u-external"):
            await asyncio.wait_for(task, 2)


async def test_closed_session_raises_naming_utterance() -> None:
    """Fails if speaking during or after session close is recorded as successful."""
    async with running_session(CallerScript([])) as h:
        adapter = output(h)
        task = asyncio.create_task(adapter.speak("u-closing", "Please leave a message."))
        await h.wait_until(
            lambda: h.audio_out.playback_starts == 1, timeout_seconds=2, what="first audio"
        )
        await h.session.aclose()
        with pytest.raises(SpeechPlaybackError, match="u-closing"):
            await asyncio.wait_for(task, 2)
        with pytest.raises(SpeechPlaybackError, match="u-closed"):
            await adapter.speak("u-closed", "Hello.")


async def test_first_audio_callback_once_per_sentence() -> None:
    """Fails if first-audio timing fires before playback, repeats, or leaks to later lines."""
    async with running_session(CallerScript([]), seconds_per_char=0.002) as h:
        timings: list[tuple[str, int]] = []
        starts: list[int] = []

        def first_audio(utterance_id: str, latency_ms: int) -> None:
            timings.append((utterance_id, latency_ms))
            starts.append(h.audio_out.playback_starts)

        adapter = LiveKitSpeechOutput(h.session, on_first_audio=first_audio)
        await adapter.speak("u1", "Hello.")
        await adapter.speak("u1", "Bye.")
        await output(h).speak("u2", "Done.")
        assert starts == [1, 2]
        assert [utterance_id for utterance_id, _ in timings] == ["u1", "u1"]
        assert all(0 <= latency_ms < 2000 for _, latency_ms in timings)


async def test_hung_playout_cut_by_utterance_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a hung LiveKit TTS stalls the actor past the floor's deadline."""
    async with running_session(CallerScript([]), seconds_per_char=0.002) as session:
        session.tts.mode = "hang"
        h = await harness(
            timeouts=TimeoutConfig(
                fixed_line_min_deadline_seconds=0.4,
                fixed_line_latin_ms_per_character=1,
                fixed_line_devanagari_ms_per_character=1,
            )
        )
        # Rewire the existing actor harness before open; production wiring is Task 8.
        deps = replace(h.actor._deps, speech=output(session), timers=AsyncioCallTimers())
        h.actor = CallActor(deps, CONFIG, h.timeouts, strict=True)
        record_dispatch(h, monkeypatch)
        await h.actor.open(UNKNOWN)
        actor_task = asyncio.create_task(h.actor.run())
        try:
            await session.wait_until(
                lambda: bool(session.tts.synthesized), timeout_seconds=2, what="hung synthesis"
            )
            await asyncio.sleep(0.03)  # first synthesis is already waiting forever
            session.tts.mode = "ok"  # only the retry can now produce audio
            await session.wait_until(
                lambda: any(isinstance(c, StopSpeaking) for c in h.dispatched),
                timeout_seconds=2,
                what="deadline stop",
            )
            await session.wait_until(
                lambda: h.actor.state.floor.current is None,
                timeout_seconds=2,
                what="completed recovery utterance",
            )
            assert not actor_task.done()
            assert h.actor.state.phase.phase is Phase.SCREENING
            assert not h.actor.state.floor.disclosure_heard  # only the pickup has been heard
            greeting, recovery = [c for c in h.dispatched if isinstance(c, Speak)]
            assert [c for c in h.dispatched if isinstance(c, StopSpeaking)] == [
                StopSpeaking(greeting.utterance_id)
            ]
            assert isinstance(recovery.content, FixedSpeech)
            expected_text = " ".join(
                part for part in (recovery.prefix, recovery.content.text) if part is not None
            )
            assert [line.text for line in h.actor.transcript] == [expected_text]
            h.actor.submit(CallerHungUp())
            result = await asyncio.wait_for(actor_task, 3)
            assert (result.resolution, result.ended_by, result.had_internal_error) == (
                Resolution.UNRESOLVED,
                EndedBy.CALLER_HUNG_UP,
                False,
            )
            bundle = await h.stores.calls.load_for_post_call(h.actor.call_id)
            logged = [
                decode_event(
                    row.kind, row.payload, event_id=row.event_id, occurred_at=row.occurred_at
                )
                for row in bundle.events
            ]
            deadline_events = [
                event
                for event in logged
                if isinstance(event, TimerFired) and event.timer is TimerName.UTTERANCE_DEADLINE
            ]
            deadline_commands = [
                command
                for command in h.dispatched
                if isinstance(command, StartTimer) and command.timer is TimerName.UTTERANCE_DEADLINE
            ]
            assert len(deadline_events) == 1
            assert len(deadline_commands) == 2
            assert deadline_events[0].generation == deadline_commands[0].generation
            assert deadline_commands[0].seconds == 0.4
            assert [(event.utterance_id, event.reason) for event in ends(logged)] == [
                (greeting.utterance_id, Interrupted("")),
                (recovery.utterance_id, Finished(expected_text)),
            ]
            assert [event.kind for event in bundle.events].index("TimerFired") < [
                event.kind for event in bundle.events
            ].index("UtteranceEnded")
            assert [turn.text for turn in bundle.turns] == [expected_text]
            assert (bundle.call.resolution, bundle.call.ended_by) == (
                Resolution.UNRESOLVED,
                EndedBy.CALLER_HUNG_UP,
            )
        finally:
            if not actor_task.done():
                h.actor.submit(CallerHungUp())
                await asyncio.wait_for(actor_task, 3)


async def test_speech_output_shared_contract() -> None:
    """Fails if the LiveKit output diverges from the fake's SpeechOutput contract."""
    from tests.contracts.runtime_contract import contract_speech_speak_then_stop

    async with running_session(CallerScript([]), seconds_per_char=0.002) as h:
        await contract_speech_speak_then_stop(lambda: output(h))


async def test_concurrent_speak_fails_without_losing_current_handle() -> None:
    """Fails if overlapping speak overwrites the handle needed to stop playing audio."""
    async with running_session(CallerScript([])) as h:
        adapter = output(h)
        task = asyncio.create_task(adapter.speak("u1", "Please leave a message."))
        await h.wait_until(
            lambda: h.audio_out.playback_starts == 1, timeout_seconds=2, what="first audio"
        )
        with pytest.raises(SpeechPlaybackError, match=r"u2.*active"):
            await adapter.speak("u2", "Hello.")
        await adapter.stop()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert h.audio_out.segments[-1].interrupted


async def test_stop_cut_by_timeout_still_frees_the_output_for_the_next_line() -> None:
    """Fails if a stop whose playout drain outlives the supervisor's speech_stop_ms bound
    leaves the old handle current, so every later line fails with 'previous playback is
    still active' (call 01a1f0dcdb1a78ac9112cc18d931fc4d ended on an error this way)."""
    async with running_session(CallerScript([])) as h:
        adapter = output(h)
        task = asyncio.create_task(adapter.speak("u1", "Please leave a message."))
        await h.wait_until(
            lambda: h.audio_out.playback_starts == 1, timeout_seconds=2, what="first audio"
        )
        # The supervisor cancels speak(), then awaits stop() under a timeout.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        playback = adapter._current
        assert playback is not None
        never_drains = asyncio.Event()

        async def hung_playout() -> None:
            await never_drains.wait()

        playback.handle.wait_for_playout = hung_playout  # type: ignore[method-assign]
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await adapter.stop()
        assert h.audio_out.segments[-1].interrupted
        await adapter.speak("u2", "Bye.")
        assert not h.audio_out.segments[-1].interrupted


async def test_missing_audio_output_fails_without_recording_unheard_text() -> None:
    """Fails if a text-only LiveKit session records unheard speech as successfully played."""
    events: list[Event] = []
    async with running_session(CallerScript([])) as h:
        h.session.output.audio = None
        adapter = output(h)
        with pytest.raises(SpeechPlaybackError, match=r"u-no-audio.*audio"):
            await adapter.speak("u-no-audio", "Hello.")
        speech = supervisor(adapter, events)
        async with asyncio.TaskGroup() as group:
            speech.attach(group)
            speech.start(
                Speak("u1", FixedSpeech("Hello Rahul."), None, "e0"),
                None,
                (),
                "en",
                time.monotonic(),
            )
            await speech.join(2000)
        assert [event.reason for event in ends(events)] == [
            Failed(TtsFailure(TtsFailureKind.ERROR), "")
        ]
        assert h.tts.synthesized == []
        assert h.audio_out.frames == []
        assert h.speeches_created == []


async def test_fast_model_stream_does_not_cancel_slow_audible_playback() -> None:
    """Fails if the model-stream deadline cancels TTS, leaving a stale active playback."""
    from receptionist.core import directives
    from receptionist.core.call.commands import DirectiveSpeech
    from tests.core.factories import caller_file

    events: list[Event] = []
    async with running_session(CallerScript([]), seconds_per_char=0.01) as h:
        adapter = output(h)
        speech = SpeechSupervisor(
            adapter,
            Responder(FakeChatModel(text=[["How can I help you?"]]), RecordingTracer()),
            events.append,
            SystemClock(),
            TimeoutConfig(responder_stream_seconds=0.08),
        )
        async with asyncio.TaskGroup() as group:
            speech.attach(group)
            speech.start(
                Speak("u1", DirectiveSpeech(directives.learn_purpose(), False), None, "e0"),
                caller_file(),
                (),
                "en",
                time.monotonic(),
            )
            await speech.join(2000)
        assert [event.reason for event in ends(events)] == [Finished("How can I help you?")]
        assert h.audio_out.segments and not h.audio_out.segments[-1].interrupted
        await adapter.speak("u2", "Bye.")
