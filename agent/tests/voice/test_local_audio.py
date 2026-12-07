"""PortAudio doubles exercise real PCM queues and measured speaker completion."""

import asyncio
from types import SimpleNamespace

import pytest
from livekit import rtc

from receptionist.voice import local_audio as audio


class Device:
    latency = 0.02

    def __init__(self, **kwargs):
        self.callback = kwargs["callback"]
        self.started = self.closed = False

    def start(self):
        self.started = True

    def stop(self):
        self.started = False

    def close(self):
        self.closed = True


@pytest.fixture
def devices(monkeypatch):
    monkeypatch.setattr(audio.sd, "check_input_settings", lambda **kw: None)
    monkeypatch.setattr(audio.sd, "check_output_settings", lambda **kw: None)
    monkeypatch.setattr(audio.sd, "RawInputStream", Device)
    monkeypatch.setattr(audio.sd, "RawOutputStream", Device)


async def test_microphone_does_not_capture_until_attached(devices):
    """Fails if constructing a mic starts capture before blocking/bridge setup."""
    mic = audio.MicInput(3)
    assert not mic._stream.started
    mic.on_attached()
    pcm = b"\x01\x00" * audio.FRAME_SAMPLES
    mic._stream.callback(pcm, audio.FRAME_SAMPLES, None, False)
    frame = await asyncio.wait_for(anext(mic), 1)
    assert bytes(frame.data) == pcm
    assert frame.sample_rate == audio.SAMPLE_RATE_HZ
    mic.on_detached()
    await mic.aclose()
    assert mic._stream.closed


async def test_speaker_finishes_after_device_writes_frames(devices):
    """Fails if enqueue/flush reports words heard before any PCM leaves the speaker."""
    speaker = audio.SpeakerOutput(4)
    speaker.on_attached()
    pcm = b"\x01\x00" * audio.FRAME_SAMPLES
    await speaker.capture_frame(rtc.AudioFrame(pcm, audio.SAMPLE_RATE_HZ, 1, audio.FRAME_SAMPLES))
    speaker.flush()
    finished = asyncio.create_task(speaker.wait_for_playout())
    await asyncio.sleep(0)
    assert not finished.done()
    output = bytearray(len(pcm))
    speaker._stream.callback(
        output,
        audio.FRAME_SAMPLES,
        SimpleNamespace(outputBufferDacTime=0.02, currentTime=0.0),
        False,
    )
    await asyncio.sleep(0)
    assert not finished.done()  # device reports another 20ms before these samples play
    result = await asyncio.wait_for(finished, 1)
    assert bytes(output) == pcm
    assert result.playback_position == 0.01
    assert not result.interrupted
    await speaker.aclose()


async def test_speaker_clear_discards_unwritten_audio(devices):
    """Fails if a stopped line drains queued PCM after barge-in or reports it as heard."""
    speaker = audio.SpeakerOutput(4)
    speaker.on_attached()
    pcm = b"\x01\x00" * audio.FRAME_SAMPLES
    await speaker.capture_frame(
        rtc.AudioFrame(pcm * 2, audio.SAMPLE_RATE_HZ, 1, 2 * audio.FRAME_SAMPLES)
    )
    output = bytearray(len(pcm))
    timing = SimpleNamespace(outputBufferDacTime=0.0, currentTime=0.0)
    speaker._stream.callback(output, audio.FRAME_SAMPLES, timing, False)
    speaker.clear_buffer()
    result = await asyncio.wait_for(speaker.wait_for_playout(), 1)
    speaker._stream.callback(output, audio.FRAME_SAMPLES, timing, False)
    assert output == bytes(len(pcm))
    assert result.interrupted
    assert result.playback_position == 0.01
    await speaker.aclose()


def test_missing_output_device_names_os_error(monkeypatch):
    """Fails if speaker validation silently selects another device or hides its OS error."""

    def unavailable(**kw):
        raise RuntimeError("OS reports no speaker")

    monkeypatch.setattr(audio.sd, "check_output_settings", unavailable)
    with pytest.raises(audio.AudioDeviceError, match=r"output device 999.*OS reports no speaker"):
        audio.SpeakerOutput(999)


async def test_capture_overflow_is_an_error_not_dropped_speech(devices):
    """Fails if local backpressure silently drops caller audio from a live call."""
    mic = audio.MicInput(3)
    frame = rtc.AudioFrame(bytes(480), audio.SAMPLE_RATE_HZ, 1, audio.FRAME_SAMPLES)
    for _ in range(51):
        mic._deliver(frame)
    frames = [await anext(mic) for _ in range(49)]
    assert len(frames) == 49
    with pytest.raises(audio.AudioDeviceError, match="audio capture queue overflow"):
        await anext(mic)
    await mic.aclose()


async def test_empty_flush_does_not_finish_next_segment_on_underrun(devices):
    """Fails if zero-audio TTS leaves a flush flag that releases the next line mid-stream."""
    speaker = audio.SpeakerOutput(4)
    speaker.on_attached()
    speaker.flush()  # prior synthesis produced no frames
    pcm = b"\x01\x00" * audio.FRAME_SAMPLES
    timing = SimpleNamespace(outputBufferDacTime=0.0, currentTime=0.0)
    await speaker.capture_frame(rtc.AudioFrame(pcm, audio.SAMPLE_RATE_HZ, 1, audio.FRAME_SAMPLES))
    finished = asyncio.create_task(speaker.wait_for_playout())
    speaker._stream.callback(bytearray(len(pcm)), audio.FRAME_SAMPLES, timing, False)
    await asyncio.sleep(0.04)  # underrun between chunks, before the real flush
    assert not finished.done()
    await speaker.capture_frame(rtc.AudioFrame(pcm, audio.SAMPLE_RATE_HZ, 1, audio.FRAME_SAMPLES))
    speaker.flush()
    speaker._stream.callback(bytearray(len(pcm)), audio.FRAME_SAMPLES, timing, False)
    result = await asyncio.wait_for(finished, 1)
    assert result.playback_position == 0.02
    assert not result.interrupted
    await speaker.aclose()


async def test_echo_uses_public_device_delays_and_shared_reference(devices, monkeypatch):
    """Fails if APM capture/render use different state or lose the measured device delays."""

    class Echo:
        def set_delay_seconds(self, seconds):
            self.delay_seconds = seconds

    monkeypatch.setattr(audio, "EchoCancellation", Echo)
    mic, speaker = audio.MicInput(3), audio.SpeakerOutput(4)
    assert audio.connect_echo_cancellation(mic, speaker)
    assert mic.echo is speaker.echo
    assert mic.latency_seconds == speaker.latency_seconds == 0.02
    assert mic.echo.delay_seconds == 0.04
    await mic.aclose()
    await speaker.aclose()
