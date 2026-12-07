"""LiveKit commits become ordered domain events, without automatic replies or policy."""

import asyncio
from dataclasses import replace

import pytest
from livekit.agents import (
    AgentSession,
    ConversationItemAddedEvent,
    ErrorEvent,
    StopResponse,
    UserInputTranscribedEvent,
    UserStateChangedEvent,
    UserTranscriptionTimeoutEvent,
    llm,
)
from livekit.agents.language import LanguageCode
from livekit.agents.stt import STTError
from structlog.testing import capture_logs

from receptionist.adapters.asyncio_timers import AsyncioCallTimers
from receptionist.brain.call.actor import CallActor
from receptionist.core.call.commands import MessageSaved, Persist, RingOwner
from receptionist.core.call.events import (
    CallerHungUp,
    CallerSpeechEnded,
    CallerSpeechStarted,
    CallerTurnFinal,
    Event,
)
from receptionist.core.models import EndedBy, OwnerMode, Resolution
from receptionist.voice.event_bridge import LiveKitEventBridge
from receptionist.voice.session_options import EndpointingSettings
from receptionist.voice.speech_output import LiveKitSpeechOutput
from tests.brain.call.test_actor import RAHUL, hang_up, harness, record_dispatch, say, started
from tests.brain.test_screener import screened
from tests.core.factories import CONFIG, OWNER
from tests.voice.fake_plugins import CallerScript, FinalTranscript, SpeechEnd, SpeechStart
from tests.voice.session_harness import running_session

TEXT = "Please tell Asha to call me about dinner."


def caller_script(text: str = TEXT, language: str = "en") -> CallerScript:
    return CallerScript([SpeechStart(0.02), FinalTranscript(0.08, text, language), SpeechEnd(0.12)])


def speaking(session: AgentSession[None]) -> None:
    session.emit(
        "user_state_changed", UserStateChangedEvent(old_state="listening", new_state="speaking")
    )


async def test_turn_events_in_order() -> None:
    """Fails if an idle turn is lost at StopResponse or domain events arrive out of order."""
    events: list[Event] = []
    script = caller_script()
    async with running_session(script) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        script.begin()
        await h.wait_until(
            lambda: any(isinstance(e, CallerTurnFinal) for e in events),
            timeout_seconds=2,
            what="committed turn",
        )
        assert events == [
            CallerSpeechStarted(),
            CallerSpeechEnded(),
            CallerTurnFinal(1, TEXT, None),
        ]
        assert h.agent.stop_responses == 1
        assert h.speeches_created == []
        bridge.detach()


async def test_vad_pause_mid_sentence_sends_no_speech_ended() -> None:
    """Fails if a VAD pause releases queued speech before the turn detector commits."""
    events: list[Event] = []
    script = CallerScript(
        [
            SpeechStart(0.02),
            FinalTranscript(0.08, "Hello", "en"),
            SpeechEnd(0.12),
            SpeechStart(0.20),
            FinalTranscript(0.28, "it's Rahul", "en"),
            SpeechEnd(0.34),
        ]
    )
    async with running_session(script) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        script.begin()
        await h.wait_until(
            lambda: bool(h.user_states and h.user_states[-1].new_state == "listening"),
            timeout_seconds=1,
            what="VAD pause",
        )
        assert events == [CallerSpeechStarted()]
        await h.wait_until(
            lambda: any(isinstance(e, CallerTurnFinal) for e in events),
            timeout_seconds=2,
            what="whole turn",
        )
        assert events == [
            CallerSpeechStarted(),
            CallerSpeechStarted(),
            CallerSpeechEnded(),
            CallerTurnFinal(1, "Hello it's Rahul", None),
        ]
        bridge.detach()


async def test_noise_turn_sends_ended_without_turn() -> None:
    """Fails if empty STT finals leave a noise barge-in holding the floor forever."""
    events: list[Event] = []
    script = caller_script("", "")
    async with running_session(script) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        script.begin()
        await h.wait_until(
            lambda: any(isinstance(e, CallerSpeechEnded) for e in events),
            timeout_seconds=2,
            what="noise turn timeout",
        )
        assert events == [CallerSpeechStarted(), CallerSpeechEnded(without_words=True)]
        # Duplicate timeout/empty commit cannot restart the silence timers twice.
        h.session.emit(
            "user_transcription_timeout",
            UserTranscriptionTimeoutEvent(speech_duration=0.1, vad_speech_started_at=0),
        )
        assert events == [CallerSpeechStarted(), CallerSpeechEnded(without_words=True)]
        bridge.detach()


async def test_turn_during_agent_line_not_dropped() -> None:
    """Fails if an uninterruptible line hides a caller commit from the domain actor."""
    events: list[Event] = []
    script = caller_script()
    async with running_session(script, seconds_per_char=0.02) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        output = LiveKitSpeechOutput(h.session)
        task = asyncio.create_task(
            output.speak("u1", "Please tell me who is calling and what this is about.")
        )
        await h.wait_until(
            lambda: h.audio_out.playback_starts == 1, timeout_seconds=2, what="agent audio"
        )
        script.begin()
        await h.wait_until(
            lambda: any(isinstance(e, CallerTurnFinal) for e in events),
            timeout_seconds=2,
            what="mid-line commit",
        )
        assert not task.done()
        assert events == [
            CallerSpeechStarted(),
            CallerSpeechEnded(),
            CallerTurnFinal(1, TEXT, None),
        ]
        assert h.agent.turns_seen == []
        await asyncio.wait_for(task, 2)
        bridge.detach()


@pytest.mark.parametrize(
    ("language", "text", "expected"),
    [
        ("ms", "हां, सही है. धन्यवाद.", "hi"),  # live: Hindi labelled Malay
        ("id", "Namaste, saya Sunil बोल रहा हूँ", "hi"),  # live: labelled Indonesian
        ("en", "Hello. मैं Swiggy से बोल रहा हूं", "hi"),  # live: Devanagari labelled English
        ("hi", "Hi, this is Rahul Sharma.", None),  # live: English labelled Hindi (vfix)
        ("ms", "Yes, that's right. Thanks, bye.", None),
        ("hi", "Haan", None),  # one marker: no signal, the call keeps its language (D5)
        (None, "नमस्ते", "hi"),
        (None, "Hello", None),
    ],
)
async def test_language_decided_from_transcript_not_vendor_label(
    language: str | None, text: str, expected: str | None
) -> None:
    """Fails if Deepgram's per-final label decides the turn's language signal or leaks through
    raw (`ms`, `id`), or leaks across turns: the transcript decides (owner ruling D1, vfix2);
    a turn with no Hindi signal carries None, so the call keeps its language (D5, vfix3)."""
    events: list[Event] = []
    async with running_session(CallerScript([])) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        for index, (content, tag, result) in enumerate(
            [(text, language, expected), ("Hello", None, None)], 1
        ):
            speaking(h.session)
            h.session.emit(
                "user_input_transcribed",
                UserInputTranscribedEvent(
                    transcript=content, is_final=True, language=LanguageCode(tag) if tag else None
                ),
            )
            with pytest.raises(StopResponse):
                await h.agent.on_user_turn_completed(
                    llm.ChatContext.empty(), llm.ChatMessage(role="user", content=[content])
                )
            assert events[-1] == CallerTurnFinal(index, content, result)
        bridge.detach()


async def test_hang_up_submitted_once() -> None:
    """Fails if explicit and session-close hangups duplicate a call end or allow late turns."""
    events: list[Event] = []
    async with running_session(CallerScript([])) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        bridge.hang_up()
        bridge.hang_up()
        speaking(h.session)
        h.session.emit(
            "conversation_item_added",
            ConversationItemAddedEvent(item=llm.ChatMessage(role="user", content=[TEXT])),
        )
        await h.session.aclose()
        assert events == [CallerHungUp()]


async def test_interim_transcripts_never_submitted() -> None:
    """Fails if interim STT text is treated as a turn or prepares a speculative reply."""
    events: list[Event] = []
    prepared: list[tuple[str, str | None]] = []
    async with running_session(CallerScript([])) as h:
        bridge = LiveKitEventBridge(
            h.session, events.append, lambda text, language: prepared.append((text, language))
        )
        bridge.attach()
        h.session.emit(
            "user_input_transcribed",
            UserInputTranscribedEvent(transcript="interim", is_final=False),
        )
        assert events == [] and prepared == []
        bridge.detach()


async def test_final_transcript_prepares_only_before_commit_while_listening() -> None:
    """Fails if speculation plays/commits text, uses a fragment, or runs while caller speaks."""
    events: list[Event] = []
    prepared: list[tuple[str, str | None]] = []
    async with running_session(CallerScript([])) as h:
        bridge = LiveKitEventBridge(
            h.session, events.append, lambda text, language: prepared.append((text, language))
        )
        bridge.attach()
        h.session.emit(
            "user_state_changed", UserStateChangedEvent(old_state="listening", new_state="speaking")
        )
        h.session.emit(
            "user_input_transcribed", UserInputTranscribedEvent(transcript="Hello", is_final=True)
        )
        assert prepared == []
        h.session.emit(
            "user_state_changed", UserStateChangedEvent(old_state="speaking", new_state="listening")
        )
        h.session.emit(
            "user_input_transcribed", UserInputTranscribedEvent(transcript="Rahul", is_final=True)
        )
        assert prepared == [("Hello Rahul", None)]
        assert events == [CallerSpeechStarted()]
        message = llm.ChatMessage(role="user", content=["Hello Rahul"])
        bridge.on_turn_committed(message)
        # Same message id on both paths never duplicates a turn.
        h.session.emit("conversation_item_added", ConversationItemAddedEvent(item=message))
        assert events == [
            CallerSpeechStarted(),
            CallerSpeechEnded(),
            CallerTurnFinal(1, "Hello Rahul", None),
        ]
        assert h.speeches_created == []
        bridge.detach()


async def test_speculative_preparation_language_from_transcript() -> None:
    """Fails if speculative preparation takes Deepgram's label as the language: an English
    final labelled `hi` would prepare a Hindi reply the committed turn then discards (owner
    ruling D1, vfix2). It passes the transcript's signal (None: no Hindi signal), exactly as
    the committed turn will carry it, and the actor resolves both the same way (D5)."""
    prepared: list[tuple[str, str | None]] = []
    async with running_session(CallerScript([])) as h:
        bridge = LiveKitEventBridge(
            h.session, lambda event: None, lambda text, language: prepared.append((text, language))
        )
        bridge.attach()
        h.session.emit(
            "user_state_changed", UserStateChangedEvent(old_state="speaking", new_state="listening")
        )
        with capture_logs() as logs:
            h.session.emit(
                "user_input_transcribed",
                UserInputTranscribedEvent(
                    transcript="Hi, this is Rahul Sharma.",
                    is_final=True,
                    language=LanguageCode("hi"),
                ),
            )
        assert prepared == [("Hi, this is Rahul Sharma.", None)]
        hints = [log for log in logs if log["event"] == "stt_language_hint_ignored"]
        assert hints == [
            {
                "event": "stt_language_hint_ignored",
                "log_level": "info",
                "stt_language": "hi",
                "language_signal": None,
            }
        ]  # the label only, never the transcript
        bridge.detach()


async def test_attach_detach_and_non_user_items() -> None:
    """Fails if callbacks duplicate/leak or agent text becomes a caller turn."""
    events: list[Event] = []
    async with running_session(CallerScript([])) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        bridge.attach()
        h.session.emit(
            "conversation_item_added",
            ConversationItemAddedEvent(item=llm.ChatMessage(role="assistant", content=[TEXT])),
        )
        assert events == []
        bridge.detach()
        bridge.detach()
        speaking(h.session)
        with pytest.raises(StopResponse):
            await h.agent.on_user_turn_completed(
                llm.ChatContext.empty(), llm.ChatMessage(role="user", content=[TEXT])
            )
        assert events == []
        bridge.attach()
        speaking(h.session)
        assert events == [CallerSpeechStarted()]
        bridge.detach()


async def test_away_and_vendor_errors_logged_without_domain_events() -> None:
    """Fails if LiveKit away/error events make business decisions or log caller text."""
    events: list[Event] = []
    async with running_session(CallerScript([])) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        error = STTError(
            timestamp=0, label="fake", error=RuntimeError("private caller text"), recoverable=True
        )
        with capture_logs() as logs:
            h.session.emit(
                "user_state_changed", UserStateChangedEvent(old_state="listening", new_state="away")
            )
            h.session.emit("error", ErrorEvent(error=error, source=h.stt))
        assert logs == [
            {"event": "caller_away", "log_level": "info"},
            {"event": "voice_vendor_error", "error_type": "RuntimeError", "log_level": "error"},
        ]
        assert events == []
        bridge.detach()


async def test_full_call_through_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if voice changes message saving or drops persisted caller events versus text mode."""
    # Saved contact in DND leaves a message; no owner reply or manual timer is needed.
    baseline = await harness(
        structured=[screened(purpose_summary="Call about dinner")],
        text=[["I'll pass that message on."]],
    )
    await baseline.stores.owner.save_profile(replace(OWNER, mode=OwnerMode.DND))
    await started(baseline, RAHUL)
    await say(baseline, 1, TEXT)
    await hang_up(baseline)
    expected = await baseline.stores.calls.load_for_post_call(baseline.actor.call_id)
    events: list[Event] = []
    script = caller_script()
    async with running_session(script, seconds_per_char=0.001) as h:
        call = await harness(
            structured=[screened(purpose_summary="Call about dinner")],
            text=[["I'll pass that message on."]],
        )
        await call.stores.owner.save_profile(replace(OWNER, mode=OwnerMode.DND))
        assert await call.directory.refresh_once()
        deps = replace(
            call.actor._deps,
            speech=LiveKitSpeechOutput(h.session),
            timers=AsyncioCallTimers(),
        )
        call.actor = CallActor(deps, CONFIG, call.timeouts, strict=True)
        record_dispatch(call, monkeypatch)

        def submit(event: Event) -> None:
            events.append(event)
            call.actor.submit(event)

        bridge = LiveKitEventBridge(h.session, submit)
        await call.actor.open(RAHUL)
        bridge.attach()
        actor_task = asyncio.create_task(call.actor.run())
        try:
            await h.wait_until(
                lambda: (
                    any(line.text == "Hello?" for line in call.actor.transcript)
                    and call.actor.state.floor.current is None
                ),
                timeout_seconds=2,
                what="greeting",
            )
            script.begin()
            await h.wait_until(
                lambda: (
                    call.actor.state.phase.message is not None
                    and call.actor.state.floor.current is None
                ),
                timeout_seconds=3,
                what="saved message and confirmation",
            )
            result = await asyncio.wait_for(actor_task, 3)
            actual = await call.stores.calls.load_for_post_call(call.actor.call_id)
            assert (result.resolution, result.ended_by, result.had_internal_error) == (
                Resolution.MESSAGE_SAVED,
                EndedBy.AGENT,
                False,
            )
            assert actual.saved_message is not None and expected.saved_message is not None
            assert actual.saved_message.brief == expected.saved_message.brief
            assert not [command for command in call.dispatched if isinstance(command, RingOwner)]
            [saved] = [
                command.item
                for command in call.dispatched
                if isinstance(command, Persist) and isinstance(command.item, MessageSaved)
            ]
            assert saved.saved.brief == expected.saved_message.brief
            assert [row.kind for row in actual.events] == [row.kind for row in expected.events]
            assert events == [
                CallerSpeechStarted(),
                CallerSpeechEnded(),
                CallerTurnFinal(1, TEXT, None),
            ]
        finally:
            bridge.detach()
            if not actor_task.done():
                call.actor.submit(CallerHungUp())
                await asyncio.wait_for(actor_task, 3)


@pytest.mark.parametrize("seconds_per_char", [0.025, 0.03, 0.035])
async def test_commit_at_line_end_delivered_exactly_once(seconds_per_char: float) -> None:
    """Fails if a commit racing playout completion is lost between the hook and history."""
    events: list[Event] = []
    script = caller_script()
    async with running_session(script, seconds_per_char=seconds_per_char) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        output = LiveKitSpeechOutput(h.session)
        task = asyncio.create_task(output.speak("u-race", "One moment."))
        await h.wait_until(
            lambda: h.audio_out.playback_starts == 1, timeout_seconds=2, what="line start"
        )
        script.begin()
        await asyncio.wait_for(task, 2)
        await h.wait_until(
            lambda: any(isinstance(e, CallerTurnFinal) for e in events),
            timeout_seconds=2,
            what="racing commit",
        )
        assert events == [
            CallerSpeechStarted(),
            CallerSpeechEnded(),
            CallerTurnFinal(1, TEXT, None),
        ]
        bridge.detach()


async def test_session_close_flushes_pending_turn_before_hangup() -> None:
    """Fails if closing the session loses already-transcribed words or orders them after hangup."""
    events: list[Event] = []
    script = caller_script()
    async with running_session(script, endpointing=EndpointingSettings(1.0, 1.5)) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        script.begin()
        await h.wait_until(
            lambda: len(h.user_states) == 2, timeout_seconds=1, what="speech ended before commit"
        )
        assert events == [CallerSpeechStarted()]
        await h.session.aclose()
        assert events == [
            CallerSpeechStarted(),
            CallerSpeechEnded(),
            CallerTurnFinal(1, TEXT, None),
            CallerHungUp(),
        ]
        bridge.detach()


async def test_empty_commit_and_timeout_deduplicate_noise() -> None:
    """Fails if an empty commit fabricates words or a late noise timeout ends the turn twice."""
    events: list[Event] = []
    async with running_session(CallerScript([])) as h:
        bridge = LiveKitEventBridge(h.session, events.append)
        bridge.attach()
        speaking(h.session)
        h.session.emit(
            "user_state_changed", UserStateChangedEvent(old_state="speaking", new_state="listening")
        )
        bridge.on_turn_committed(llm.ChatMessage(role="user", content=["  "]))
        h.session.emit(
            "user_transcription_timeout",
            UserTranscriptionTimeoutEvent(speech_duration=0.1, vad_speech_started_at=0),
        )
        assert events == [CallerSpeechStarted(), CallerSpeechEnded(without_words=True)]
        bridge.detach()


async def test_bridge_requires_running_receptionist_agent() -> None:
    """Fails if attach silently omits the idle-turn hook or lets bridges overwrite it."""
    from livekit.agents import Agent

    from receptionist.voice.session_options import build_session, start_session
    from tests.voice.fake_plugins import FakeSTT, FakeTTS, FakeTurnDetector, FakeVAD

    script = CallerScript([])
    session = build_session(
        FakeSTT(script), FakeTTS(), FakeVAD(script), FakeTurnDetector(), EndpointingSettings(0.2, 1)
    )
    bridge = LiveKitEventBridge(session, lambda event: None)
    with pytest.raises(RuntimeError, match="Agent"):
        bridge.attach()
    await start_session(session, Agent(instructions=""))
    try:
        with pytest.raises(ValueError, match="ReceptionistAgent"):
            bridge.attach()
    finally:
        await session.aclose()
    async with running_session(CallerScript([])) as h:
        first = LiveKitEventBridge(h.session, lambda event: None)
        second = LiveKitEventBridge(h.session, lambda event: None)
        first.attach()
        with pytest.raises(RuntimeError, match="already bound"):
            second.attach()
        second.detach()  # failed attach must not unbind the first bridge
        first.detach()
        second.attach()
        second.detach()


async def test_final_before_commit_waits_for_screening_on_callers_floor() -> None:
    """Fails if final STT starts a Responder before commit and a screening decision."""
    from receptionist.core.call.state import Speaker as FloorSpeaker
    from tests.brain.test_screener import screened

    # A delivery follow-up without a direct drop-off quote uses the contextual Responder.
    actor_harness = await harness(
        structured=[screened(purpose="delivery", purpose_summary="parcel at the gate")],
        text=[["Informed reply."]],
    )
    await started(actor_harness, RAHUL)
    actor = actor_harness.actor
    spoken_before = list(actor_harness.speech.spoken)
    events: list[Event] = []

    def submit(event: Event) -> None:
        events.append(event)
        actor.submit(event)

    async with running_session(CallerScript([])) as session_harness:
        bridge = LiveKitEventBridge(session_harness.session, submit, actor.prepare_reply)
        bridge.attach()
        speaking(session_harness.session)
        await actor.run_until_idle()
        assert actor.state.floor.speaker is FloorSpeaker.CALLER
        session_harness.session.emit(
            "user_state_changed", UserStateChangedEvent(old_state="speaking", new_state="listening")
        )
        session_harness.session.emit(
            "user_input_transcribed",
            UserInputTranscribedEvent(
                transcript="I have a parcel at the gate.", is_final=True, language="en"
            ),
        )
        await asyncio.sleep(0)
        assert actor_harness.model.text_calls == []
        assert actor_harness.speech.spoken == spoken_before
        assert events == [CallerSpeechStarted()]
        assert actor.state.floor.speaker is FloorSpeaker.CALLER
        with pytest.raises(StopResponse):
            await session_harness.agent.on_user_turn_completed(
                llm.ChatContext.empty(),
                llm.ChatMessage(role="user", content=["I have a parcel at the gate."]),
            )
        await actor.run_until_idle()
        assert events == [
            CallerSpeechStarted(),
            CallerSpeechEnded(),
            CallerTurnFinal(1, "I have a parcel at the gate.", None),
        ]
        assert len(actor_harness.model.text_calls) == 1
        assert actor._speech.speculative_hits == 0
        assert actor_harness.speech.sentences().count("Informed reply.") == 1
        bridge.detach()
    await hang_up(actor_harness)
