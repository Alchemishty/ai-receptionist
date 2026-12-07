"""Run one scripted call through the production voice composition and check it.

The call is built by `build_voice_call` (Task 8), exactly as console mode builds it, with the
scripted caller line as the microphone, the recording ear as the speaker and
`ScriptedOwnerPhone` as the owner's phone. Stores are in memory, seeded with the demo data.
Caller lines are synthesized (or read from the cache) before the call starts, so nothing
extra runs on the speaking path. Receptionist audio stays in memory.
"""

from __future__ import annotations

import asyncio
import io
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace

import structlog
from livekit import rtc

from receptionist.brain.call.actor import CallResult
from receptionist.brain.ports.storage import EntryPoint, Speaker
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.greeting import PICKUP_HELLO
from receptionist.core.ids import NumberE164
from receptionist.voice.composition import VoiceCall, VoicePlugins, VoiceSettings, build_voice_call
from receptionist.voice.harness.caller_audio import CallerAudioCache, compress_silence
from receptionist.voice.harness.caller_line import ScriptedCallerLine
from receptionist.voice.harness.checks import (
    CallObservation,
    CheckResult,
    CommittedTurn,
    check_barge_in_stop,
    check_disclosure_heard_first,
    check_expectation,
    check_no_dead_air_beyond,
    check_no_overlap_beyond,
    inter_sentence_gaps_ms,
    match_caller_turns,
    stage_latencies,
)
from receptionist.voice.harness.ear import RecordingEar
from receptionist.voice.harness.report import ScriptResult, TurnDetectorChoice
from receptionist.voice.harness.script import CallScript, SayOver
from receptionist.voice.harness.timeline import measure_timelines
from receptionist.voice.owner_phone import ScriptedOwnerPhone

_log = structlog.get_logger()

type Transcriber = Callable[[rtc.AudioFrame], Awaitable[str]]

BARGE_IN_BUDGET_MS = 200  # spec §7.10
# Builder's call: the filler (900 ms) plus TTS first audio (≤ 300 ms) plus endpointing and VAD
# (≤ 800 ms together) is the longest a live caller should wait for any receptionist audio.
DEAD_AIR_BUDGET_MS = 2_000
INTER_SENTENCE_MAX_GAP_MS = 2_000  # a longer pause is a wait for the caller, not a sentence gap
MAX_CALL_SECONDS = 120.0
HANG_UP_DRAIN_SECONDS = 20.0  # after a forced hang-up, the actor's bounded close


@dataclass(frozen=True)
class HarnessVendors:
    """The runner's own vendors, built by `voice/harness/composition.py`."""

    caller_audio: CallerAudioCache
    transcribe: Transcriber


def _receptionist_busy(call: VoiceCall) -> bool:
    """A screening filler must not release the scripted caller into its next line."""
    state = call.actor.state
    return (
        state.floor.current is not None
        or state.floor.queued is not None
        or state.floor.pending_retry is not None
        or bool(state.phase.running_screenings)
    )


async def run_script(
    script: CallScript,
    settings: VoiceSettings,
    turn_detector: TurnDetectorChoice,
    *,
    vendors: HarnessVendors,
    plugins: VoicePlugins | None = None,
    repeat_index: int = 0,
    max_call_seconds: float = MAX_CALL_SECONDS,
) -> ScriptResult:
    text = replace(settings.text, database=None, seed_in_memory=True)
    settings = replace(settings, text=text, turn_detector=turn_detector)
    sample_rate_hz = vendors.caller_audio.sample_rate_hz
    pcm_by_line: dict[tuple[str, str], bytes] = {}
    for step in script.spoken_steps():
        raw = await vendors.caller_audio.pcm(step.text, step.language)
        pcm_by_line[(step.text, step.language)] = compress_silence(raw, sample_rate_hz)
    owner_step = script.owner_step()
    owner = ScriptedOwnerPhone(
        owner_step.answer if owner_step else "ignore",
        owner_step.after_ms if owner_step else 0,
        output=io.StringIO(),  # the card is not part of the report
    )
    ear = RecordingEar()
    holder: list[VoiceCall] = []
    line = ScriptedCallerLine(
        script.steps,
        pcm_by_line,
        ear,
        sample_rate_hz=vendors.caller_audio.sample_rate_hz,
        receptionist_busy=lambda: _receptionist_busy(holder[0]),
    )
    call = await build_voice_call(
        settings, line, ear, owner, plugins=plugins, entry_point=EntryPoint.SCRIPTED
    )
    holder.append(call)
    if script.blocked:
        await _block_number(call, script.caller_number)
    caller_turns: list[CommittedTurn] = []

    def on_turn(speaker: Speaker, turn_text: str, latency_ms: Mapping[str, int]) -> None:
        if speaker is Speaker.CALLER:
            caller_turns.append(CommittedTurn(time.monotonic(), turn_text))

    call.actor.observation.on_turn = on_turn
    error: str | None = None
    try:
        result, error = await _run_call(call, line, script.caller_number, max_call_seconds)
    finally:
        await owner.aclose()
        await ear.aclose()
    ended_at_seconds = time.monotonic()
    latency = call.actor.observation.latency
    barge_in_stops_ms = latency.barge_in_stops_ms if latency is not None else ()
    bundle = await call.stores.calls.load_for_post_call(result.call_id)
    notices = await call.stores.notices.list_unseen()
    caller_file = call.actor.caller_file
    agent_turns = [
        turn for turn in bundle.turns if turn.speaker is Speaker.AGENT and turn.text.strip()
    ]
    separate_pickup = bool(agent_turns and agent_turns[0].text.strip() == PICKUP_HELLO)
    first_agent = next(iter(agent_turns[int(separate_pickup) :]), None)
    skip_pickup_audio = separate_pickup and not agent_turns[0].was_interrupted
    disclosure = (
        fixed_lines(
            first_agent.language if first_agent else "en", caller_file.owner
        ).disclosure_sentence
        if caller_file is not None
        else None
    )
    heard, transcript_error = await _transcribe_first_heard(
        ear, vendors.transcribe, separate_pickup=skip_pickup_audio
    )
    observation = CallObservation(
        resolution=bundle.call.resolution,
        ended_by=bundle.call.ended_by,
        was_answered=bundle.call.was_answered,
        saved_message=bundle.saved_message is not None,
        owner_rung=any(event.kind == "OwnerRung" for event in bundle.events),
        turns=bundle.turns,
        notice_kinds=tuple(notice.kind for notice in notices if notice.call_id == result.call_id),
        caller_lines=tuple(line.lines),
        caller_turns=tuple(caller_turns),
        receptionist_speech=ear.speech_intervals(),
        first_heard_transcript=heard,
        disclosure_sentence=disclosure,
        caller_frames_consumed=line.frames_sent,
        call_ended_at_seconds=ended_at_seconds,
        barge_in_stops_ms=barge_in_stops_ms,
    )
    checks = [
        check_expectation(observation, script.expect),
        check_disclosure_heard_first(observation),
        check_no_overlap_beyond(observation, barge_in_budget_ms=BARGE_IN_BUDGET_MS),
        check_no_dead_air_beyond(observation, silence_budget_ms=DEAD_AIR_BUDGET_MS),
        check_barge_in_stop(
            observation,
            has_barge_in=any(isinstance(step, SayOver) for step in script.steps),
            barge_in_budget_ms=BARGE_IN_BUDGET_MS,
        ),
    ]
    if transcript_error is not None:
        checks.append(CheckResult(name="ear_transcript", passed=False, detail=transcript_error))
    if line.wait_timeouts:
        detail = f"caller gave up waiting for a reply before: {line.wait_timeouts}"
        checks.append(CheckResult(name="receptionist_replied", passed=False, detail=detail))
    fillers = (
        {
            filler
            for language in ("en", "hi")
            for filler in fixed_lines(language, caller_file.owner).fillers
        }
        if caller_file is not None
        else set()
    )
    hits, misses = call.actor.speculative_counts()
    return ScriptResult(
        script=script.name,
        turn_detector=turn_detector,
        repeat_index=repeat_index,
        call_id=str(result.call_id),
        checks=tuple(checks),
        turns=stage_latencies(bundle.turns, fillers),
        timelines=measure_timelines(
            tuple(call.actor.observation.timeline.turns.values()), line.lines, ear.played
        ),
        lines=match_caller_turns(line.lines, caller_turns),
        inter_sentence_gaps_ms=inter_sentence_gaps_ms(
            [segment.interval for segment in ear.segments],
            line.lines,
            max_gap_ms=INTER_SENTENCE_MAX_GAP_MS,
        ),
        speculative_hits=hits,
        speculative_misses=misses,
        caller_keyterms=caller_file.keyterms if caller_file is not None else (),
        barge_in_stops_ms=barge_in_stops_ms,
        transcript=tuple(
            f"{turn.speaker.value}[{turn.language}]: {turn.text}" for turn in bundle.turns
        ),
        error=error,
    )


async def _block_number(call: VoiceCall, number_e164: str) -> None:
    await call.stores.blocks.block(NumberE164(number_e164), None)
    if not await call.directory.refresh_once():
        raise RuntimeError(f"blocked script: directory refresh failed after blocking {number_e164}")


async def _run_call(
    call: VoiceCall, line: ScriptedCallerLine, number: str, max_call_seconds: float
) -> tuple[CallResult, str | None]:
    run = asyncio.create_task(call.run(number))
    hang_up = asyncio.create_task(line.hang_up_requested.wait())
    error: str | None = None
    try:
        done, _ = await asyncio.wait(
            {run, hang_up}, timeout=max_call_seconds, return_when=asyncio.FIRST_COMPLETED
        )
        if run not in done:
            if hang_up in done:
                call.hang_up()
            else:
                error = f"call still live after {max_call_seconds:g} s; hung up by the runner"
                _log.error("voice_script_timeout", max_call_seconds=max_call_seconds)
                call.hang_up()
        return await asyncio.wait_for(run, HANG_UP_DRAIN_SECONDS), error
    finally:
        hang_up.cancel()


async def _transcribe_first_heard(
    ear: RecordingEar, transcribe: Transcriber, *, separate_pickup: bool
) -> tuple[str | None, str | None]:
    """(transcript, error). No audio heard is not an error here; the checks judge it."""
    audio = ear.audio_until_first_completed_segment(skip_completed=int(separate_pickup))
    if audio is None:
        return None, None
    try:
        return await transcribe(audio), None
    except Exception as error:
        _log.error("voice_ear_transcript_failed", error_type=type(error).__name__)
        return None, f"ear transcript failed: {type(error).__name__}: {error}"
