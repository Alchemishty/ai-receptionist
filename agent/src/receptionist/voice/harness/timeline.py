"""Add scripted PCM evidence to server milestones without relabelling estimates as truth."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, computed_field

from receptionist.voice.harness.checks import CallerLine
from receptionist.voice.harness.ear import SPEECH_RMS_THRESHOLD, PlayedFrame, pcm_rms
from receptionist.voice.timeline import TurnTimeline


class MeasuredTurnTimeline(BaseModel):
    model_config = ConfigDict(frozen=True)

    turn_index: int
    clock: str = "process_monotonic"
    speech_end_source: str = "scripted_pcm_10ms_energy_threshold"
    playback_source: str = "recording_ear_pcm_energy_threshold"
    timestamps_seconds: dict[str, float]

    @computed_field  # type: ignore[prop-decorator]  # pydantic computed property
    @property
    def actual_speech_end_to_first_audible_ms(self) -> int | None:
        end = self.timestamps_seconds.get("actual_speech_end")
        audible = self.timestamps_seconds.get("first_meaningful_audible")
        return None if end is None or audible is None else round((audible - end) * 1000)


def _audible_at_seconds(played: PlayedFrame) -> float | None:
    frame = played.frame
    pcm = bytes(frame.data)
    samples_per_window = max(1, frame.sample_rate // 100)  # 10 ms, like caller PCM
    window_bytes = samples_per_window * frame.num_channels * 2
    for offset in range(0, len(pcm), window_bytes):
        if pcm_rms(pcm[offset : offset + window_bytes]) >= SPEECH_RMS_THRESHOLD:
            return played.started_at_seconds + offset / (frame.sample_rate * frame.num_channels * 2)
    return None


def measure_timelines(
    turns: Sequence[TurnTimeline], lines: Sequence[CallerLine], played: Sequence[PlayedFrame]
) -> tuple[MeasuredTurnTimeline, ...]:
    results: list[MeasuredTurnTimeline] = []
    for turn in turns:
        timestamps = dict(turn.timestamps_seconds)
        commit = timestamps.get("turn_committed")
        if commit is not None:
            for index, line in enumerate(lines):
                next_start = (
                    lines[index + 1].speech.start_seconds if index + 1 < len(lines) else None
                )
                if line.speech.start_seconds <= commit and (
                    next_start is None or commit < next_start
                ):
                    timestamps["actual_speech_end"] = line.speech.end_seconds
                    break
        start = timestamps.get("server_first_reply_playback")
        end = timestamps.get("server_first_reply_playback_ended")
        if start is not None and end is not None:
            for frame in played:
                # The output invokes playback_started just after timestamping the frame.
                audible = _audible_at_seconds(frame)
                if audible is not None and start - 0.001 <= audible < end:
                    timestamps["first_meaningful_audible"] = audible
                    break
        results.append(
            MeasuredTurnTimeline(turn_index=turn.turn_index, timestamps_seconds=timestamps)
        )
    return tuple(results)
