"""Per-call voice measurements (voice design §6.5).

Feeds identify a caller turn or utterance explicitly; late metrics never use "the active
line" as a guess. Timestamp feeds use the Clock's monotonic-seconds origin. Composition
(Task 8) supplies bridge/VAD timestamps, correlated SDK metrics, speech-output callbacks,
and LlmCallRecorded items observed by a write-sink tap. No I/O is awaited by a feed or take.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from math import isfinite
from types import MappingProxyType

import structlog
from livekit.agents.metrics import EOUMetrics, TTSMetrics

from receptionist.brain.ports.call_runtime import Clock, LlmCallRecorded
from receptionist.brain.ports.models import ModelRole
from receptionist.brain.ports.tracing import Tracer
from receptionist.core.config import TimeoutConfig
from receptionist.core.ids import CallId

_log = structlog.get_logger()

# Endpointing shares the VAD/turn-detection budget; it is not an extra summand in the
# owner's end-to-end budget. Barge-in is the separate <=200 ms target in spec §7.10.
STAGE_BUDGETS_MS: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        "vad_end_ms": (100, 300),
        "endpointing_ms": (100, 300),
        "stt_final_ms": (150, 400),
        "responder_first_token_ms": (300, 800),
        "tts_first_audio_ms": (100, 300),
        "network_ms": (50, 150),
        "caller_finished_to_first_audio_ms": (700, 1950),
        "barge_in_stop_ms": (0, 200),
    }
)


@dataclass(frozen=True)
class _CallerTiming:
    last_speech_frame_at_seconds: float | None
    stages: Mapping[str, int]


@dataclass
class _UtteranceTiming:
    turn_index: int
    caller: _CallerTiming | None
    stages: dict[str, int] = field(default_factory=dict)
    barge_in_at_seconds: float | None = None
    vendor_first_byte_ms: int | None = None


class VoiceLatency:
    """One collector per call. The root drains span tasks with flush before tracer shutdown.

    begin_utterance freezes the caller association. Non-reply prefix/filler callbacks must
    pass is_reply=False. Only the first reply sentence sets the primary first-audio fields.
    """

    def __init__(
        self, clock: Clock, tracer: Tracer, call_id: CallId, timeouts: TimeoutConfig
    ) -> None:
        self._clock = clock
        self._tracer = tracer
        self._call_id = call_id
        self._timeouts = timeouts
        self._callers: dict[int, _CallerTiming] = {}
        self._utterances: dict[str, _UtteranceTiming] = {}
        self._consumed: set[str] = set()
        self._span_tasks: set[asyncio.Task[None]] = set()
        # Every measured barge-in stop of the call. The actor writes no agent turn for an
        # interrupted line with no fully played sentence, so `take` alone would drop it.
        self._barge_in_stops_ms: list[int] = []

    def record_caller_turn(
        self,
        turn_index: int,
        *,
        last_speech_frame_at_seconds: float | None,
        vad_ended_at_seconds: float | None,
        final_transcript_at_seconds: float | None,
        committed_at_seconds: float,
    ) -> None:
        if turn_index < 1:
            raise ValueError(f"turn_index {turn_index}: caller turns start at 1")
        timestamps = {
            "last_speech_frame_at_seconds": last_speech_frame_at_seconds,
            "vad_ended_at_seconds": vad_ended_at_seconds,
            "final_transcript_at_seconds": final_transcript_at_seconds,
            "committed_at_seconds": committed_at_seconds,
        }
        for name, value in timestamps.items():
            if value is not None and not isfinite(value):
                raise ValueError(f"{name}: expected finite seconds")
        if last_speech_frame_at_seconds is not None:
            if (
                vad_ended_at_seconds is not None
                and vad_ended_at_seconds < last_speech_frame_at_seconds
            ):
                raise ValueError(
                    "vad_ended_at_seconds: must not precede last_speech_frame_at_seconds"
                )
            if committed_at_seconds < last_speech_frame_at_seconds:
                raise ValueError(
                    "committed_at_seconds: must not precede last_speech_frame_at_seconds"
                )
        stages: dict[str, int] = {}
        if last_speech_frame_at_seconds is not None:
            if vad_ended_at_seconds is not None:
                stages["vad_end_ms"] = _milliseconds(
                    vad_ended_at_seconds - last_speech_frame_at_seconds
                )
            if final_transcript_at_seconds is not None:
                stages["stt_final_ms"] = _milliseconds(
                    final_transcript_at_seconds - last_speech_frame_at_seconds
                )
        if last_speech_frame_at_seconds is not None:
            # LiveKit EOU starts at the backdated VAD speech end, not the later
            # notification. It includes VAD detection; do not add these stages.
            stages["endpointing_ms"] = _milliseconds(
                committed_at_seconds - last_speech_frame_at_seconds
            )
        self._callers[turn_index] = _CallerTiming(last_speech_frame_at_seconds, stages)

    def begin_utterance(self, utterance_id: str, turn_index: int) -> None:
        if not utterance_id.strip():
            raise ValueError("utterance_id: must not be blank")
        if utterance_id in self._utterances or utterance_id in self._consumed:
            raise ValueError(f"utterance {utterance_id}: already registered")
        if turn_index < 0:
            raise ValueError(f"turn_index {turn_index}: must be >= 0")
        caller = self._callers.get(turn_index)
        self._utterances[utterance_id] = _UtteranceTiming(
            turn_index, caller, dict(caller.stages) if caller else {}
        )

    def record_first_audio(
        self, utterance_id: str, tts_first_audio_ms: int, *, is_reply: bool = True
    ) -> None:
        timing = self._timing(utterance_id)
        if timing is None or not is_reply or "tts_first_audio_ms" in timing.stages:
            return
        _nonnegative_ms("tts_first_audio_ms", tts_first_audio_ms)
        timing.stages["tts_first_audio_ms"] = tts_first_audio_ms
        if timing.caller is not None and timing.caller.last_speech_frame_at_seconds is not None:
            timing.stages["caller_finished_to_first_audio_ms"] = _milliseconds(
                self._clock.monotonic_seconds() - timing.caller.last_speech_frame_at_seconds
            )

    def record_barge_in(self, utterance_id: str) -> None:
        timing = self._timing(utterance_id)
        if timing is not None and timing.barge_in_at_seconds is None:
            timing.barge_in_at_seconds = self._clock.monotonic_seconds()

    def record_playback_stopped(self, utterance_id: str) -> None:
        timing = self._timing(utterance_id)
        if (
            timing is not None
            and timing.barge_in_at_seconds is not None
            and "barge_in_stop_ms" not in timing.stages
        ):
            stop_ms = _milliseconds(self._clock.monotonic_seconds() - timing.barge_in_at_seconds)
            timing.stages["barge_in_stop_ms"] = stop_ms
            self._barge_in_stops_ms.append(stop_ms)

    @property
    def barge_in_stops_ms(self) -> tuple[int, ...]:
        return tuple(self._barge_in_stops_ms)

    def record_llm_call(self, utterance_id: str, item: LlmCallRecorded) -> None:
        timing = self._timing(utterance_id)
        record = item.record
        if (
            timing is None
            or record.role != ModelRole.RESPONDER.value
            or record.first_token_ms is None
        ):
            return
        _nonnegative_ms("responder_first_token_ms", record.first_token_ms)
        timing.stages.setdefault("responder_first_token_ms", record.first_token_ms)

    def record_metrics(
        self, utterance_id: str, metrics: EOUMetrics | TTSMetrics, *, is_reply: bool = True
    ) -> None:
        timing = self._timing(utterance_id)
        if timing is None or not is_reply:
            return
        if isinstance(metrics, EOUMetrics):
            _finite_seconds("end_of_utterance_delay", metrics.end_of_utterance_delay)
            _finite_seconds("transcription_delay", metrics.transcription_delay)
            # SDK zeros mean no speech end was detected, not a measured 0 ms stage.
            if metrics.end_of_utterance_delay > 0:
                timing.stages.setdefault(
                    "endpointing_ms", _milliseconds(metrics.end_of_utterance_delay)
                )
            if metrics.transcription_delay > 0:
                timing.stages.setdefault("stt_final_ms", _milliseconds(metrics.transcription_delay))
        else:
            _finite_seconds("TTS ttfb", metrics.ttfb)
        if (
            isinstance(metrics, TTSMetrics)
            and metrics.ttfb >= 0
            and timing.vendor_first_byte_ms is None
        ):
            # Vendor first byte is not say-to-speaker first audio. Keep it as a span
            # diagnostic only; the output's on_first_audio supplies the primary stage.
            timing.vendor_first_byte_ms = _milliseconds(metrics.ttfb)

    def record_network(
        self,
        utterance_id: str,
        *,
        request_sent_at_seconds: float,
        first_byte_at_seconds: float,
        vendor_processing_ms: int | None,
    ) -> None:
        timing = self._timing(utterance_id)
        if timing is None or vendor_processing_ms is None:
            return
        _finite_seconds("request_sent_at_seconds", request_sent_at_seconds)
        _finite_seconds("first_byte_at_seconds", first_byte_at_seconds)
        _nonnegative_ms("vendor_processing_ms", vendor_processing_ms)
        network_ms = (
            _milliseconds(first_byte_at_seconds - request_sent_at_seconds) - vendor_processing_ms
        )
        if network_ms < 0:
            raise ValueError(
                f"utterance {utterance_id}: network_ms is negative; check timing origins"
            )
        timing.stages["network_ms"] = network_ms

    def _timing(self, utterance_id: str) -> _UtteranceTiming | None:
        if utterance_id in self._consumed:
            return None
        if utterance_id not in self._utterances:
            raise ValueError(
                f"utterance {utterance_id}: begin_utterance must be called before recording"
            )
        return self._utterances[utterance_id]

    def take(self, utterance_id: str) -> Mapping[str, int]:
        timing = self._utterances.pop(utterance_id, None)
        if timing is None:
            return {}
        self._consumed.add(utterance_id)
        stages = dict(timing.stages)
        if stages:
            task = asyncio.create_task(self._emit_spans(utterance_id, timing, stages))
            self._span_tasks.add(task)
            task.add_done_callback(self._span_tasks.discard)
        return stages

    async def _emit_spans(
        self, utterance_id: str, timing: _UtteranceTiming, stages: Mapping[str, int]
    ) -> None:
        try:
            async with asyncio.timeout(self._timeouts.db_background_write_ms / 1000):
                for stage, milliseconds in stages.items():
                    async with self._tracer.span(
                        "voice_stage",
                        call_id=self._call_id,
                        utterance_id=utterance_id,
                        stage=stage,
                        ms=milliseconds,
                        turn_index=timing.turn_index,
                        budget_ms_max=STAGE_BUDGETS_MS[stage][1],
                    ) as span:
                        if (
                            stage == "tts_first_audio_ms"
                            and timing.vendor_first_byte_ms is not None
                        ):
                            span.set(vendor_first_byte_ms=timing.vendor_first_byte_ms)
        except Exception as error:
            _log.warning(
                "voice_latency_span_failed",
                call_id=self._call_id,
                utterance_id=utterance_id,
                error_type=type(error).__name__,
            )

    async def emit_timeline(self, turn_index: int, timestamps: Mapping[str, float]) -> None:
        """Persist raw milestones after the call; diagnostics overlap and are never summed."""
        async with asyncio.timeout(self._timeouts.db_background_write_ms / 1000):
            async with self._tracer.span(
                "voice_turn_timeline",
                call_id=self._call_id,
                turn_index=turn_index,
                clock="process_monotonic",
                speech_end_source="sdk_wall_time_estimate",
                playback_source="server_output_callback",
            ) as span:
                for name, at_seconds in timestamps.items():
                    span.set(**{f"{name}_at_seconds": at_seconds})

    async def flush(self) -> None:
        """Join bounded background span tasks; never called on the speaking path."""
        if self._span_tasks:
            await asyncio.gather(*tuple(self._span_tasks))


def _milliseconds(seconds: float) -> int:
    if not isfinite(seconds):
        raise ValueError("latency seconds: expected a finite value")
    return round(seconds * 1000)


def _nonnegative_ms(name: str, value: int) -> None:
    if value < 0:
        raise ValueError(f"{name}: must be >= 0 ms")


def _finite_seconds(name: str, value: float) -> None:
    if not isfinite(value):
        raise ValueError(f"{name}: expected finite seconds")
