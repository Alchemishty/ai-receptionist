"""The LiveKit behaviour gate (voice design §6.1, §6.2; plan 2 task 1).

The design rests on these LiveKit 1.8.12 behaviours with LiveKit's interruption off and every
line uninterruptible. Each test runs the real `AgentSession` on the fake plugins. If one fails
after a LiveKit upgrade, the voice plan's assumptions no longer hold: stop and take it to the
owner rather than working around it.
"""

from __future__ import annotations

import asyncio

import pytest

from tests.voice.fake_plugins import CallerScript, FinalTranscript, SpeechEnd, SpeechStart
from tests.voice.session_harness import UserStateSeen, running_session

LONG_LINE = (
    "Namaste, you have reached the owner's phone and I am the assistant who answers "
    "it for him, so please tell me who is calling and what it is about"
)
CALLER_TEXT = "Haan, main Rahul bol raha hoon"


def _caller_over_the_line() -> CallerScript:
    """The caller talks from 0.2 s to 0.8 s after the script begins."""
    return CallerScript([SpeechStart(0.2), FinalTranscript(0.6, CALLER_TEXT, "hi"), SpeechEnd(0.8)])


async def test_vad_reports_speech_while_agent_speaks() -> None:
    """Fails if, while an uninterruptible line plays, VAD stops reporting the caller speaking
    or the STT stops receiving the caller's real audio (barge-in and mid-line turns would be
    lost)."""
    script = _caller_over_the_line()
    async with running_session(script) as harness:
        handle = harness.session.say(LONG_LINE, allow_interruptions=False, add_to_chat_ctx=False)
        await harness.wait_until(
            lambda: harness.audio_out.playback_starts == 1,
            timeout_seconds=2,
            what="the line to start playing",
        )
        assert harness.stt.voiced_frames_received == 0
        script.begin()
        await harness.wait_until(
            lambda: (script.elapsed_seconds() or 0.0) >= 0.9,
            timeout_seconds=2,
            what="the caller to finish",
        )

        assert not handle.done(), "the line must still be playing for this test to mean anything"
        assert UserStateSeen(new_state="speaking", agent_state="speaking") in harness.user_states
        # 0.6 s of caller speech is 30 frames of 20 ms; allow for frames still in flight.
        assert harness.stt.voiced_frames_received >= 20


async def test_turn_committed_during_uninterruptible_line_reaches_history() -> None:
    """Fails if a caller turn committed while an uninterruptible line plays is dropped from the
    conversation history, or if LiveKit cuts the line because of it."""
    script = _caller_over_the_line()
    async with running_session(script) as harness:
        line_seconds = harness.tts.audio_seconds(LONG_LINE)
        handle = harness.session.say(LONG_LINE, allow_interruptions=False, add_to_chat_ctx=False)
        await harness.wait_until(
            lambda: harness.audio_out.playback_starts == 1,
            timeout_seconds=2,
            what="the line to start playing",
        )
        script.begin()
        await harness.wait_until(
            lambda: harness.user_texts_added() != [],
            timeout_seconds=3,
            what="the caller's turn in the conversation history",
        )

        assert not handle.done(), "the turn must commit while the line is still playing"
        assert harness.user_texts_added() == [CALLER_TEXT]
        # LiveKit's mid-line branch skips the turn hook (agent_activity.py, "skipping reply to
        # user input, current speech generation cannot be interrupted").
        assert harness.agent.turns_seen == []

        await asyncio.wait_for(handle.wait_for_playout(), timeout=line_seconds + 2)
        assert handle.interrupted is False
        assert len(harness.audio_out.segments) == 1
        assert harness.audio_out.segments[0].interrupted is False
        assert harness.audio_out.segments[0].position_seconds == pytest.approx(
            line_seconds, abs=0.05
        )


async def test_force_interrupt_stops_uninterruptible_line() -> None:
    """Fails if `SpeechHandle.interrupt(force=True)` can't stop an uninterruptible line, the
    only way our `stop()` cuts the receptionist off (design §6.1)."""
    async with running_session(CallerScript([])) as harness:
        line_seconds = harness.tts.audio_seconds(LONG_LINE)
        handle = harness.session.say(LONG_LINE, allow_interruptions=False, add_to_chat_ctx=False)
        await harness.wait_until(
            lambda: harness.audio_out.playback_starts == 1,
            timeout_seconds=2,
            what="the line to start playing",
        )
        await asyncio.sleep(0.3)
        with pytest.raises(RuntimeError, match="does not allow interruptions"):
            handle.interrupt()

        handle.interrupt(force=True)
        await asyncio.wait_for(handle.wait_for_playout(), timeout=1.0)

        assert handle.interrupted is True
        assert len(harness.audio_out.segments) == 1
        assert harness.audio_out.segments[0].interrupted is True
        played_at_stop = harness.audio_out.played_seconds
        assert played_at_stop < line_seconds / 2
        await asyncio.sleep(0.2)
        assert harness.audio_out.played_seconds == played_at_stop


async def test_no_turn_hook_reply_after_stop_response() -> None:
    """Fails if a caller turn while the receptionist is silent makes LiveKit create a speech
    (a reply the actor didn't ask for) once `on_user_turn_completed` raises `StopResponse`."""
    script = CallerScript(
        [SpeechStart(0.1), FinalTranscript(0.4, CALLER_TEXT, "hi"), SpeechEnd(0.6)]
    )
    async with running_session(script) as harness:
        script.begin()
        await harness.wait_until(
            lambda: harness.agent.turns_seen != [], timeout_seconds=3, what="the turn hook"
        )
        await asyncio.sleep(0.5)  # room for any reply LiveKit might start

        assert harness.agent.turns_seen == [CALLER_TEXT]
        # With no LLM, this proves no automatic reply; the separate agent unit test
        # directly proves StopResponse itself. This gate alone cannot distinguish them.
        assert harness.agent.stop_responses == 1
        assert harness.speeches_created == []
        assert harness.session.current_speech is None
        assert harness.tts.synthesized == []


async def test_idle_turn_reaches_the_hook_and_not_the_history() -> None:
    """Fails if a turn committed while the receptionist is silent stops reaching the turn hook
    (a dropped turn) or starts reaching the conversation history as well (the bridge would
    count it twice). With `StopResponse`, LiveKit adds an idle turn's message to the history
    only when it generates a reply, which it never does here."""
    script = CallerScript(
        [SpeechStart(0.1), FinalTranscript(0.4, CALLER_TEXT, "hi"), SpeechEnd(0.6)]
    )
    async with running_session(script) as harness:
        script.begin()
        await harness.wait_until(
            lambda: harness.agent.turns_seen != [], timeout_seconds=3, what="the turn hook"
        )
        await asyncio.sleep(0.3)

        assert harness.agent.turns_seen == [CALLER_TEXT]
        assert harness.user_texts_added() == []
