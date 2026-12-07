"""The runner's recording ear: in-memory receptionist audio with play timestamps."""

import ast
import asyncio
import builtins
import inspect
import io
import os
import pathlib
import time

from livekit import rtc

from receptionist.voice.harness import ear as ear_module
from receptionist.voice.harness.ear import RecordingEar

SAMPLE_RATE_HZ = 24_000


def frame(seconds: float, amplitude: int) -> rtc.AudioFrame:
    samples = round(seconds * SAMPLE_RATE_HZ)
    pcm = amplitude.to_bytes(2, "little", signed=True) * samples
    return rtc.AudioFrame(pcm, SAMPLE_RATE_HZ, 1, samples)


async def test_ear_never_writes_audio_to_disk(monkeypatch, tmp_path):
    """Fails if the recording ear writes receptionist (call) audio to disk (main spec §2: no
    call audio stored), or loses the frames it must keep in memory for the checks."""
    monkeypatch.chdir(tmp_path)

    def refuse(*args, **kwargs):
        raise AssertionError(f"the ear touched the filesystem: {args!r}")

    for owner, name in [
        (builtins, "open"),
        (io, "open"),
        (os, "open"),
        (pathlib.Path, "open"),
        (pathlib.Path, "write_bytes"),
    ]:
        monkeypatch.setattr(owner, name, refuse)

    ear = RecordingEar()
    finished = asyncio.Event()
    ear.on("playback_finished", lambda _: finished.set())
    for _ in range(5):
        await ear.capture_frame(frame(0.02, 3_000))
    for _ in range(5):
        await ear.capture_frame(frame(0.02, 0))
    ear.flush()
    await asyncio.wait_for(finished.wait(), 2)
    await ear.aclose()

    assert list(tmp_path.iterdir()) == []
    assert round(ear.played_seconds, 3) == 0.2
    intervals = ear.speech_intervals()
    assert len(intervals) == 1
    assert 90 <= intervals[0].duration_ms <= 120
    assert [segment.interrupted for segment in ear.segments] == [False]
    heard = ear.audio_until_first_completed_segment()
    assert heard is not None and heard.samples_per_channel == round(0.2 * SAMPLE_RATE_HZ)

    source = ast.parse(inspect.getsource(ear_module))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(source)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in (node.names if isinstance(node, ast.Import) else [ast.alias(node.module)])
    }
    assert imported.isdisjoint({"os", "io", "pathlib", "wave", "tempfile", "shutil", "soundfile"})
    calls = {
        node.func.id
        for node in ast.walk(source)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "open" not in calls


async def test_ear_clear_buffer_marks_segment_interrupted():
    """Fails if a barge-in clear keeps playing buffered audio or reports the cut line as
    completed (the overlap check and the disclosure check would read the wrong audio)."""
    ear = RecordingEar()
    finished = asyncio.Event()
    ear.on("playback_finished", lambda _: finished.set())
    for _ in range(20):
        await ear.capture_frame(frame(0.02, 3_000))
    await asyncio.sleep(0.05)
    assert ear.is_playing
    ear.clear_buffer()
    await asyncio.wait_for(finished.wait(), 1)
    await ear.aclose()
    assert ear.played_seconds < 0.15
    assert [segment.interrupted for segment in ear.segments] == [True]
    assert not ear.is_playing
    assert ear.audio_until_first_completed_segment() is None


async def test_cleared_frame_counts_only_what_played_before_the_clear():
    """Fails if a barge-in clear lets the in-flight frame keep playing, or records it at its
    full duration: up to one TTS chunk of overlap that never reached the caller (review I1)."""
    ear = RecordingEar()
    finished = asyncio.Event()
    ear.on("playback_finished", lambda _: finished.set())
    await ear.capture_frame(frame(0.1, 3_000))  # one 100 ms TTS chunk
    await asyncio.sleep(0.02)
    cleared_at = time.monotonic()
    ear.clear_buffer()
    await asyncio.wait_for(finished.wait(), 1)
    stopped_after = time.monotonic() - cleared_at
    await ear.aclose()
    assert stopped_after < 0.03  # playback stops at the clear, not at the chunk's end
    assert ear.played_seconds < 0.05
    [interval] = ear.speech_intervals()
    assert interval.end_seconds <= cleared_at + 0.01
    assert [segment.interrupted for segment in ear.segments] == [True]
