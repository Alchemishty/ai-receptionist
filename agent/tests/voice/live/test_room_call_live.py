"""A browser-style voice call through LiveKit Cloud and the running voice worker (Plan 3b
Task 8). The test joins as the caller with the Python `livekit.rtc` SDK, speaks one cached
synthetic caller line, and measures the receptionist's first reply over WebRTC. Run, with the
API's database, the LiveKit variables and a running `receptionist-voice worker --dev`:

    cd agent && set -a && . ./.env && set +a && \\
        DATABASE_URL=... uv run pytest -m live tests/voice/live/test_room_call_live.py -s

Without a live worker heartbeat it skips, naming what to start. Call audio is never stored:
the caller line comes from the harness's synthetic cache, and agent frames are only measured.
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from livekit import rtc

from receptionist.adapters.livekit_rooms.rooms import LiveKitCallRooms
from receptionist.adapters.postgres.pool import PostgresTarget, create_pool
from receptionist.adapters.postgres.read_model import PostgresCallReadModel
from receptionist.voice.composition import VoiceSettings
from receptionist.voice.harness.composition import CALLER_SAMPLE_RATE_HZ, harness_vendors

pytestmark = pytest.mark.live

CALLER_NUMBER = "+919990000101"  # Rahul Sharma in the demo contacts
CALLER_LINE = "Hi, this is Rahul, just calling to say hello"
FRAME_MS = 10
# A small source queue makes capture_frame back-pressure in real time, so "the caller's last
# frame was captured" is at most this long before it plays (the default queue is 1,000 ms,
# which overstated room_first_any_audio_ms by up to a second).
SOURCE_QUEUE_MS = 20
LOUD_SAMPLE = 500  # an agent frame with a sample above this carries speech, not silence
GREETING_QUIET_SECONDS = 1.0  # the greeting is over once the agent is quiet this long
WORKER_ALIVE = timedelta(seconds=45)
TIMEOUT_SECONDS = 60.0


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.fail(f"{name}: required for the live room test")
    return value


def _is_loud(frame: rtc.AudioFrame) -> bool:
    samples = memoryview(frame.data).cast("h") if frame.data.format != "h" else frame.data
    return any(abs(sample) > LOUD_SAMPLE for sample in samples)


class AgentEar:
    """Times of loud agent frames received over WebRTC (measured, never kept)."""

    def __init__(self) -> None:
        self.first_loud_at: float | None = None
        self.last_loud_at: float | None = None
        self.loud_after: dict[str, float] = {}
        self.tasks: set[asyncio.Task[None]] = set()

    def listen(self, track: rtc.RemoteTrack) -> None:
        task = asyncio.create_task(self._read(rtc.AudioStream(track)))
        self.tasks.add(task)

    async def _read(self, stream: rtc.AudioStream) -> None:
        async for event in stream:
            if _is_loud(event.frame):
                now = time.monotonic()
                self.first_loud_at = self.first_loud_at or now
                self.last_loud_at = now

    async def first_loud_after(self, moment: float) -> float:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            while self.last_loud_at is None or self.last_loud_at <= moment:
                await asyncio.sleep(0.005)
        # The first loud frame after `moment` is at most one poll interval before last_loud_at.
        return self.last_loud_at


class CallerMic:
    """One task feeds the published track: queued speech frames, else silence. (Two tasks
    capturing into one AudioSource fail with InvalidState.)"""

    def __init__(self, source: rtc.AudioSource) -> None:
        self._source = source
        self._samples = CALLER_SAMPLE_RATE_HZ * FRAME_MS // 1000
        self._speech: list[bytes] = []
        self._spoken = asyncio.Event()
        self._spoken.set()
        self.task = asyncio.create_task(self._feed())

    async def say(self, pcm: bytes) -> float:
        """Speak `pcm` in real time; returns when its last frame was captured."""
        size = self._samples * 2
        self._speech = [pcm[i : i + size].ljust(size, b"\0") for i in range(0, len(pcm), size)]
        self._spoken.clear()
        await self._spoken.wait()
        return time.monotonic()

    async def _feed(self) -> None:
        silence = b"\0" * self._samples * 2
        while True:
            chunk = self._speech.pop(0) if self._speech else silence
            await self._source.capture_frame(
                rtc.AudioFrame(chunk, CALLER_SAMPLE_RATE_HZ, 1, self._samples)
            )
            if not self._speech and not self._spoken.is_set():
                self._spoken.set()


async def _rows(pool: asyncpg.Pool, call_id: str) -> list[tuple[str, str]]:
    rows = await pool.fetch(
        "SELECT speaker, text FROM call_turns WHERE call_id = $1 ORDER BY turn_seq", call_id
    )
    return [(row["speaker"], row["text"]) for row in rows]


async def test_room_call_live() -> None:
    """Fails if a browser-style room call doesn't dispatch the worker, announce the call id,
    greet, hear the caller and reply over WebRTC, or store the call's turns. Prints
    `room_first_any_audio_ms`: the caller's last captured frame (at most SOURCE_QUEUE_MS before it
    plays) to the first loud agent frame received. This can be filler; it is not a
    meaningful-response measurement or latency acceptance test. The reference is the last
    captured frame, including cached TTS padding, rather than the caller's actual speech end."""
    settings = VoiceSettings.from_environment()
    database_url = _required("DATABASE_URL")
    rooms = LiveKitCallRooms(
        _required("LIVEKIT_URL"), _required("LIVEKIT_API_KEY"), _required("LIVEKIT_API_SECRET")
    )
    pool = await create_pool(PostgresTarget(database_url))
    try:
        last_seen = await PostgresCallReadModel(pool).worker_last_seen("receptionist")
        if last_seen is None or datetime.now(UTC) - last_seen > WORKER_ALIVE:
            pytest.skip(
                "no live voice worker heartbeat: start `receptionist-voice worker --dev` against "
                "this DATABASE_URL"
            )
        async with harness_vendors(settings) as vendors:
            caller_pcm = await vendors.caller_audio.pcm(CALLER_LINE, "en")
        ticket = await rooms.start(CALLER_NUMBER, permit_id=None)
        room = rtc.Room()
        ear = AgentEar()
        attributes: dict[str, str] = {}

        def on_track(track: rtc.RemoteTrack, *_: object) -> None:
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                ear.listen(track)

        def on_attributes(_: object, participant: rtc.Participant) -> None:
            attributes.update(participant.attributes)

        room.on("track_subscribed", on_track)
        room.on("participant_attributes_changed", on_attributes)
        await room.connect(ticket.livekit_url, ticket.participant_token)
        source = rtc.AudioSource(CALLER_SAMPLE_RATE_HZ, 1, queue_size_ms=SOURCE_QUEUE_MS)
        track = rtc.LocalAudioTrack.create_audio_track("caller", source)
        await room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
        )
        mic = CallerMic(source)
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                while attributes.get("call_status") != "answered" or ear.first_loud_at is None:
                    await asyncio.sleep(0.05)
                while (
                    ear.last_loud_at is None
                    or time.monotonic() - ear.last_loud_at < GREETING_QUIET_SECONDS
                ):
                    await asyncio.sleep(0.05)
            call_id = attributes["call_id"]
            caller_ended_at = await mic.say(caller_pcm)
            reply_at = await ear.first_loud_after(caller_ended_at)
            room_first_any_audio_ms = round((reply_at - caller_ended_at) * 1000)
            print(f"room_first_any_audio_ms={room_first_any_audio_ms} call_id={call_id}")
            async with asyncio.timeout(TIMEOUT_SECONDS):
                while not any(speaker == "caller" for speaker, _ in await _rows(pool, call_id)):
                    await asyncio.sleep(0.2)
            turns = await _rows(pool, call_id)
            print(f"turns={turns}")
            assert turns[0][0] == "agent"  # the greeting (with the AI disclosure) comes first
            assert any(speaker == "caller" for speaker, _ in turns)
            # A measurement, not a gate: the latency budget is judged by the owner (L51).
            assert room_first_any_audio_ms > 0
        finally:
            mic.task.cancel()
            await room.disconnect()
            for task in ear.tasks:
                task.cancel()
        async with asyncio.timeout(TIMEOUT_SECONDS):
            while (
                await pool.fetchval("SELECT ended_at FROM calls WHERE call_id = $1", call_id)
                is None
            ):
                await asyncio.sleep(0.2)
        row = await pool.fetchrow(
            "SELECT entry_point, ended_by FROM calls WHERE call_id = $1", call_id
        )
        assert (row["entry_point"], row["ended_by"]) == ("voice_room", "caller_hung_up")
    finally:
        await pool.close()
