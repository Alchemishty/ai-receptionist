"""The scripted caller's audio line (voice design §7.2 "The runner")."""

import asyncio
import time

from livekit import rtc

from receptionist.voice.harness.caller_line import ScriptedCallerLine
from receptionist.voice.harness.ear import RecordingEar
from receptionist.voice.harness.script import HangUp, Say, SayOver, StaySilent

SAMPLE_RATE_HZ = 24_000


def tone(seconds: float, amplitude: int = 3_000) -> bytes:
    return amplitude.to_bytes(2, "little", signed=True) * round(seconds * SAMPLE_RATE_HZ)


def frame(seconds: float, amplitude: int = 3_000) -> rtc.AudioFrame:
    return rtc.AudioFrame(tone(seconds, amplitude), SAMPLE_RATE_HZ, 1, round(seconds * 24_000))


def is_voiced(audio: rtc.AudioFrame) -> bool:
    return any(audio.data)


async def first_voiced(line: ScriptedCallerLine, ear: RecordingEar) -> tuple[float, int]:
    """Read the line like the session does; return the ear's played seconds and the number of
    silent frames read when the first voiced frame arrives."""
    silent_frames = 0
    while True:
        audio = await line.__anext__()
        if is_voiced(audio):
            return ear.played_seconds, silent_frames
        silent_frames += 1


async def test_say_over_starts_after_agent_audio():
    """Fails if a scripted barge-in starts before the receptionist has been heard for
    after_agent_audio_ms (the barge-in would land in the wrong place, or before any line),
    or if the line records the wrong time for the caller's speech."""
    ear = RecordingEar()
    line = ScriptedCallerLine(
        [SayOver(text="Sorry, one thing", language="en", after_agent_audio_ms=200)],
        {("Sorry, one thing", "en"): tone(0.05)},
        ear,
        sample_rate_hz=SAMPLE_RATE_HZ,
    )
    line.on_attached()
    reader = asyncio.create_task(first_voiced(line, ear))
    await asyncio.sleep(0.15)  # nothing heard yet: the caller must keep waiting
    assert not reader.done()
    heard_from = time.monotonic()
    for _ in range(25):
        await ear.capture_frame(frame(0.02))
    played_seconds, silent_frames = await asyncio.wait_for(reader, 2)
    while len(line.lines) < 1:
        await line.__anext__()
    await ear.aclose()

    assert 0.2 <= played_seconds < 0.3
    assert silent_frames >= 30  # ~0.15 s waiting plus 0.2 s of receptionist audio, 10 ms frames
    spoken = line.lines[0]
    assert spoken.text == "Sorry, one thing"
    assert spoken.speech.start_seconds - heard_from >= 0.2
    assert 45 <= spoken.speech.duration_ms <= 60


async def test_say_waits_for_receptionist_to_finish_then_pause():
    """Fails if a scripted answer talks over the receptionist's line, or starts before the
    receptionist has said anything since the previous caller line."""
    ear = RecordingEar()
    busy = True
    line = ScriptedCallerLine(
        [Say(text="Hi", language="en", pause_ms=100), StaySilent(seconds=0.05), HangUp()],
        {("Hi", "en"): tone(0.03)},
        ear,
        sample_rate_hz=SAMPLE_RATE_HZ,
        receptionist_busy=lambda: busy,
    )
    line.on_attached()
    reader = asyncio.create_task(first_voiced(line, ear))
    for _ in range(5):
        await ear.capture_frame(frame(0.02))
    ear.flush()
    await asyncio.sleep(0.3)  # audio finished, but the floor is still the receptionist's
    assert not reader.done()
    busy = False
    released_at = time.monotonic()
    await asyncio.wait_for(reader, 1)
    assert time.monotonic() - released_at >= 0.1
    while not line.hang_up_requested.is_set():
        await line.__anext__()
    await ear.aclose()
    assert [spoken.text for spoken in line.lines] == ["Hi"]
    assert line.wait_timeouts == []


def test_caller_timestamps_include_frame_delivery_delay(monkeypatch):
    """Fails if event-loop backlog backdates actual caller audio to its scheduled due time."""
    ear = RecordingEar()
    line = ScriptedCallerLine([], {}, ear, sample_rate_hz=SAMPLE_RATE_HZ)
    line._next_due_seconds = 10
    monkeypatch.setattr("receptionist.voice.harness.caller_line.time.monotonic", lambda: 10.5)
    assert line._now_seconds() == 10.5
