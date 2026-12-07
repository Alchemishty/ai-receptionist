"""Root-side measurement taps. They observe commands/events without changing decisions.

Producer ContextVars associate model rows and SDK speech metrics with their originating
utterance, including a speculative producer whose utterance is assigned only on a hit.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping, Sequence
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import structlog
from livekit.agents import (
    MetricsCollectedEvent,
    SpeechCreatedEvent,
    UserInputTranscribedEvent,
    UserStateChangedEvent,
)
from livekit.agents.metrics import EOUMetrics, TTSMetrics

from receptionist.brain.call.actor import ActorDeps, CallActor
from receptionist.brain.call.speech_supervisor import ResponderInput
from receptionist.brain.ports.call_context import bind_call
from receptionist.brain.ports.call_runtime import Clock, LlmCallRecorded, WriteItem, WriteSink
from receptionist.brain.ports.models import ChatModel
from receptionist.brain.ports.storage import Speaker
from receptionist.brain.ports.tracing import Tracer
from receptionist.brain.responder import Responder
from receptionist.brain.sentences import SentenceChunker
from receptionist.brain.transcript import TranscriptLine
from receptionist.core.call.commands import (
    Command,
    DirectiveSpeech,
    FixedSpeech,
    RingOwner,
    RunScreener,
    Speak,
)
from receptionist.core.call.events import (
    CallerFileReady,
    CallerSpeechStarted,
    CallerTurnFinal,
    Event,
    OwnerAnswered,
    OwnerDeclined,
    ScreeningCompleted,
    ScreeningFailed,
    TimerFired,
    TimerName,
    UtteranceEnded,
)
from receptionist.core.call.state import UtteranceKind
from receptionist.core.config import PolicyConfig, TimeoutConfig
from receptionist.core.directive import Directive
from receptionist.core.fixed_lines import fixed_lines
from receptionist.core.models import CallerFile
from receptionist.voice.latency import VoiceLatency
from receptionist.voice.speech_output import LiveKitSpeechOutput, SpeechPlaybackError
from receptionist.voice.timeline import VoiceTimeline, is_waiting_sentence

_log = structlog.get_logger()
type TurnListener = Callable[[Speaker, str, Mapping[str, int]], None]


@dataclass
class _ModelOwner:
    utterance_id: str | None = None


_model_owner: ContextVar[_ModelOwner | None] = ContextVar("voice_model_owner", default=None)
_sentence_owner: ContextVar[tuple[str, bool] | None] = ContextVar(
    "voice_sentence_owner", default=None
)


class VoiceObservation:
    def __init__(self, clock: Clock) -> None:
        self.timeline = VoiceTimeline(clock)
        self.latency: VoiceLatency | None = None
        self.on_turn: TurnListener | None = None
        self._last_speech_seconds: float | None = None
        self._vad_end_seconds: float | None = None
        self._final_seconds: float | None = None
        self._sdk_speeches: dict[str, tuple[str, bool]] = {}

    def measure(self, operation: Callable[[], None]) -> None:
        """Optional measurements cannot change call progress or hide their own failure."""
        try:
            operation()
        except Exception as error:
            _log.warning("voice_measurement_failed", error_type=type(error).__name__)

    def take(self, utterance_id: str) -> Mapping[str, int]:
        return self.latency.take(utterance_id) if self.latency is not None else {}

    def on_user_state(self, event: UserStateChangedEvent) -> None:
        if event.new_state == "listening":
            # Pinned SDK backdates created_at to VAD speech end (silence/inference
            # excluded). Convert wall time to the Clock's monotonic origin now.
            self._vad_end_seconds = self.timeline.clock.monotonic_seconds()
            self._last_speech_seconds = self._vad_end_seconds + event.created_at - time.time()
        elif event.new_state == "speaking":
            self._last_speech_seconds = self._vad_end_seconds = None

    def on_transcription(self, event: UserInputTranscribedEvent) -> None:
        if event.is_final and event.transcript.strip():
            self._final_seconds = self.timeline.clock.monotonic_seconds()

    def caller_turn(self, turn_index: int) -> None:
        for milestone, timestamp in (
            ("vad_estimated_speech_end", self._last_speech_seconds),
            ("vad_detected", self._vad_end_seconds),
            ("stt_final", self._final_seconds),
        ):
            if timestamp is not None:
                self.timeline.record(turn_index, milestone, timestamp)
        self.timeline.record(turn_index, "turn_committed")
        if self.latency is not None:
            try:
                self.latency.record_caller_turn(
                    turn_index,
                    last_speech_frame_at_seconds=self._last_speech_seconds,
                    vad_ended_at_seconds=self._vad_end_seconds,
                    final_transcript_at_seconds=self._final_seconds,
                    committed_at_seconds=self.timeline.clock.monotonic_seconds(),
                )
            except ValueError as error:
                _log.warning("voice_measurement_failed", error_type=type(error).__name__)
        self._last_speech_seconds = self._vad_end_seconds = self._final_seconds = None

    def on_speech_created(self, event: SpeechCreatedEvent) -> None:
        owner = _sentence_owner.get()
        if owner is not None:
            self._sdk_speeches[event.speech_handle.id] = owner

    def on_metrics(self, event: MetricsCollectedEvent) -> None:
        metrics = event.metrics
        if not isinstance(metrics, EOUMetrics | TTSMetrics):
            return
        owner = self._sdk_speeches.get(metrics.speech_id or "")
        if owner is not None and self.latency is not None:
            latency = self.latency
            self.measure(lambda: latency.record_metrics(owner[0], metrics, is_reply=owner[1]))

    async def flush(self) -> None:
        if self.latency is not None:
            await self.latency.flush()
            for turn in self.timeline.turns.values():
                try:
                    await self.latency.emit_timeline(turn.turn_index, turn.timestamps_seconds)
                except Exception as error:
                    _log.warning("voice_timeline_write_failed", error_type=type(error).__name__)


class ObservedResponder(Responder):
    """Timestamp the existing model stream without changing its input or output."""

    def __init__(self, model: ChatModel, tracer: Tracer, timeline: VoiceTimeline) -> None:
        super().__init__(model, tracer)
        self._timeline = timeline

    async def reply(
        self,
        caller_file: CallerFile,
        transcript: Sequence[TranscriptLine],
        directive: Directive,
        *,
        is_final_line: bool,
    ) -> AsyncGenerator[str]:
        owner = _model_owner.get()
        turn_index = self._timeline.utterance_turns.get(owner.utterance_id or "", 0) if owner else 0
        self._timeline.record(turn_index, "responder_started")
        stream = super().reply(caller_file, transcript, directive, is_final_line=is_final_line)
        chunker = SentenceChunker()
        try:
            async with aclosing(stream):
                async for chunk in stream:
                    if chunk:
                        self._timeline.record(turn_index, "responder_first_token")
                    if chunker.feed(chunk):
                        self._timeline.record(turn_index, "responder_first_sentence_ready")
                    yield chunk
                if chunker.flush():
                    self._timeline.record(turn_index, "responder_first_sentence_ready")
        finally:
            self._timeline.record(turn_index, "responder_stream_ended")


class _ObservedSink:
    def __init__(self, sink: WriteSink, observation: VoiceObservation) -> None:
        self._sink = sink
        self._observation = observation

    def put(self, item: WriteItem) -> None:
        self._sink.put(item)
        owner = _model_owner.get()
        latency = self._observation.latency
        if (
            isinstance(item, LlmCallRecorded)
            and owner is not None
            and owner.utterance_id is not None
            and latency is not None
        ):
            utterance_id = owner.utterance_id
            self._observation.measure(lambda: latency.record_llm_call(utterance_id, item))


class ObservedActor(CallActor):
    """Composition-root tap on existing synchronous seams; no reducer or policy override."""

    def __init__(
        self,
        deps: ActorDeps,
        config: PolicyConfig,
        timeouts: TimeoutConfig,
        observation: VoiceObservation,
    ) -> None:
        super().__init__(deps, config, timeouts)
        self.observation = observation
        self.caller_file: CallerFile | None = None
        self._cause_turns: dict[str, int] = {}
        self._ring_turns: dict[str, int] = {}
        self._utterance_turns: dict[str, int] = {}
        self._speculation: tuple[ResponderInput, _ModelOwner] | None = None

    @contextmanager
    def _call_context(self) -> Iterator[None]:
        with bind_call(
            self.call_id, self._config.config_version, _ObservedSink(self._writes, self.observation)
        ):
            yield

    def submit(self, event: Event) -> None:
        latency = self.observation.latency
        if isinstance(event, CallerFileReady):
            self.caller_file = event.caller_file
        if isinstance(event, ScreeningCompleted | ScreeningFailed):
            self.observation.timeline.record(event.turn_index, "screening_completed")
        if isinstance(event, CallerTurnFinal):
            self.observation.caller_turn(event.turn_index)
        elif isinstance(event, CallerSpeechStarted) and self._state is not None:
            current = self.state.floor.current
            if current is not None and latency is not None:
                self.observation.measure(lambda: latency.record_barge_in(current.utterance_id))
        super().submit(event)

    def _log_event(self, event: Event) -> None:
        # Commands may wait behind another line or the caller's floor. Preserve the
        # original cause rather than associating them with newer caller activity.
        if isinstance(event, CallerTurnFinal | ScreeningCompleted | ScreeningFailed):
            turn_index = max(0, event.turn_index)
        elif isinstance(event, OwnerAnswered | OwnerDeclined):
            turn_index = self._ring_turns.get(event.ring_id, 0)
        elif isinstance(event, TimerFired) and event.timer is TimerName.SCREENING_WAIT:
            turn_index = self.state.phase.latest_turn_index
        elif isinstance(event, UtteranceEnded):
            turn_index = self._utterance_turns.pop(event.utterance_id, 0)
        else:
            turn_index = 0  # timers/owner answers are not new caller reply measurements
        self._cause_turns[event.event_id] = turn_index
        super()._log_event(event)

    def speculative_counts(self) -> tuple[int, int]:
        """(hits, misses) of the speculative Responder start, for the audio runner's report."""
        return self._speech.speculative_hits, self._speech.speculative_misses

    def prepare_reply(self, text: str, language: str | None) -> None:
        owner = _ModelOwner()
        before = self._speech._prepared
        token = _model_owner.set(owner)
        try:
            super().prepare_reply(text, language)
        finally:
            _model_owner.reset(token)
        prepared = self._speech._prepared
        if prepared is not None and prepared is not before:
            self._speculation = (prepared.request, owner)

    def _dispatch(self, command: Command) -> None:
        if isinstance(command, RingOwner):
            self._ring_turns.setdefault(command.ring_id, self.state.phase.latest_turn_index)
        if isinstance(command, RunScreener):
            self.observation.timeline.record(command.turn_index, "screening_started")
        if not isinstance(command, Speak):
            super()._dispatch(command)
            return
        current = self.state.floor.current
        is_reply = (
            current is not None
            and current.utterance_id == command.utterance_id
            and current.kind in (UtteranceKind.DIRECTIVE, UtteranceKind.GREETING)
        )
        cause_turn = self._cause_turns.get(command.cause_event_id, 0) if is_reply else 0
        waiting = isinstance(command.content, FixedSpeech) and is_waiting_sentence(
            command.content.text
        )
        turn_index = cause_turn if not waiting else 0
        self.observation.timeline.begin_reply(
            command.utterance_id, cause_turn, meaningful=not waiting
        )
        self._utterance_turns[command.utterance_id] = turn_index
        latency = self.observation.latency
        if latency is not None:
            self.observation.measure(
                lambda: latency.begin_utterance(command.utterance_id, turn_index)
            )
        owner = _ModelOwner(command.utterance_id)
        file = self.state.phase.caller_file
        if isinstance(command.content, DirectiveSpeech) and file is not None:
            request = ResponderInput(
                file.snapshot_version,
                tuple(self.transcript),
                command.content.directive,
                command.content.is_final_line,
                self.state.phase.language,
            )
            if (
                self._speculation is not None
                and self._speculation[0] == request
                and self._speech._prepared is not None
                and self._speech._prepared.request == request
            ):
                self._speculation[1].utterance_id = command.utterance_id
        self._speculation = None
        token = _model_owner.set(owner)
        try:
            super()._dispatch(command)
        finally:
            _model_owner.reset(token)

    def _put_turn(
        self,
        turn_index: int,
        speaker: Speaker,
        text: str,
        language: str,
        was_interrupted: bool,
        latency_ms: dict[str, int],
    ) -> None:
        super()._put_turn(turn_index, speaker, text, language, was_interrupted, latency_ms)
        if self.observation.on_turn is not None:
            listener = self.observation.on_turn
            self.observation.measure(lambda: listener(speaker, text, latency_ms))


class VoiceSpeech:
    """Bind LiveKit after caller-file lookup; label prefix/filler and playout per producer."""

    def __init__(self, observation: VoiceObservation) -> None:
        self.delegate: LiveKitSpeechOutput | None = None
        self.actor: ObservedActor | None = None
        self._observation = observation
        self._current: str | None = None
        self._is_reply: dict[str, bool] = {}

    async def speak(self, utterance_id: str, sentence: str) -> None:
        if self.delegate is None or self.actor is None:
            raise SpeechPlaybackError(f"utterance {utterance_id}: voice session is unavailable")
        file = self.actor.state.phase.caller_file
        language = self.actor.state.phase.language
        lines = fixed_lines(language, file.owner) if file is not None else None
        # Disclosure has a fixed prefix; the actor's floor retains whether it was heard.
        not_replies = {lines.disclosure_sentence, *lines.fillers} if lines is not None else set()
        is_reply = sentence not in not_replies and not is_waiting_sentence(sentence)
        if is_reply:
            self._observation.timeline.record(
                self._observation.timeline.utterance_turns.get(utterance_id, 0),
                "first_reply_tts_requested",
            )
        self._is_reply[utterance_id] = is_reply
        self._current = utterance_id
        token = _sentence_owner.set((utterance_id, is_reply))
        sentence_started_at_seconds = self._observation.timeline.clock.monotonic_seconds()
        try:
            await self.delegate.speak(utterance_id, sentence)
        except asyncio.CancelledError:
            raise
        else:
            self._current = None
        finally:
            timeline = self._observation.timeline
            turn_index = timeline.utterance_turns.get(utterance_id, 0)
            turn = timeline.turns.get(turn_index)
            first_playback = (
                turn.timestamps_seconds.get("server_first_reply_playback") if turn else None
            )
            if (
                is_reply
                and first_playback is not None
                and first_playback >= sentence_started_at_seconds
            ):
                timeline.record(turn_index, "server_first_reply_playback_ended")
            _sentence_owner.reset(token)

    def first_audio(self, utterance_id: str, latency_ms: int) -> None:
        self._observation.timeline.playback(
            utterance_id, meaningful=self._is_reply.get(utterance_id, False)
        )
        if self._observation.latency is not None:
            latency = self._observation.latency
            self._observation.measure(
                lambda: latency.record_first_audio(
                    utterance_id, latency_ms, is_reply=self._is_reply.get(utterance_id, False)
                )
            )

    async def stop(self) -> None:
        utterance_id = self._current
        if self.delegate is not None:
            await self.delegate.stop()
        if utterance_id is not None and self._observation.latency is not None:
            latency = self._observation.latency
            self._observation.measure(lambda: latency.record_playback_stopped(utterance_id))
        self._current = None
