"""Room audio for browser calls: caller audio is subscribed only on connect, and input is left
detached so the event bridge attaches first (Plan 2 order)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar, cast

from livekit import rtc
from livekit.agents import AgentSession

from receptionist.voice import room_audio
from receptionist.voice.room_audio import RoomCallAudio


@dataclass
class FakePublication:
    kind: int
    subscribed: bool = False

    def set_subscribed(self, subscribed: bool) -> None:
        self.subscribed = subscribed


@dataclass
class FakeParticipant:
    track_publications: dict[str, FakePublication]


@dataclass
class FakeRoom:
    remote_participants: dict[str, FakeParticipant]
    handlers: dict[str, list[Callable[..., Any]]] = field(default_factory=dict)

    def on(self, event: str, callback: Callable[..., Any]) -> None:
        self.handlers.setdefault(event, []).append(callback)

    def off(self, event: str, callback: Callable[..., Any]) -> None:
        self.handlers[event].remove(callback)


class FakeInputs:
    def __init__(self) -> None:
        self.audio: object | None = None


class FakeSession:
    def __init__(self) -> None:
        self.input = FakeInputs()


class FakeRoomIO:
    """RoomIO's observable contract: start attaches input to the session synchronously."""

    instances: ClassVar[list[FakeRoomIO]] = []

    def __init__(self, session: FakeSession, room: FakeRoom, *, options: object) -> None:
        self.session, self.room, self.options = session, room, options
        self.audio_input, self.audio_output = object(), object()
        self.closed = False
        FakeRoomIO.instances.append(self)

    async def start(self) -> None:
        self.session.input.audio = self.audio_input

    async def aclose(self) -> None:
        self.closed = True


def room_with_caller() -> tuple[FakeRoom, FakePublication, FakePublication]:
    audio = FakePublication(rtc.TrackKind.KIND_AUDIO)
    video = FakePublication(rtc.TrackKind.KIND_VIDEO)
    room = FakeRoom({"caller": FakeParticipant({"a": audio, "v": video})})
    return room, audio, video


async def test_caller_audio_is_subscribed_only_on_connect(monkeypatch) -> None:
    """Fails if building room audio subscribes the caller before the call is answered, or
    connect subscribes video or misses audio published later."""
    monkeypatch.setattr(room_audio, "RoomIO", FakeRoomIO)
    room, audio, video = room_with_caller()
    call_audio = RoomCallAudio(cast(rtc.Room, room))  # the fake has the parts RoomCallAudio uses
    assert not audio.subscribed  # nothing happens until connect
    session = FakeSession()
    audio_in, audio_out = await call_audio.connect(cast(AgentSession[None], session))
    assert (audio.subscribed, video.subscribed) == (True, False)
    late = FakePublication(rtc.TrackKind.KIND_AUDIO)
    for handler in room.handlers["track_published"]:
        handler(late, room.remote_participants["caller"])
    assert late.subscribed
    room_io = FakeRoomIO.instances[-1]
    assert (audio_in, audio_out) == (room_io.audio_input, room_io.audio_output)
    assert session.input.audio is None  # VoiceCall enables input after the bridge attaches


async def test_room_io_never_closes_or_deletes_on_its_own(monkeypatch) -> None:
    """Fails if RoomIO may close the session on a disconnect or delete the room itself,
    bypassing the worker's CallerHungUp and the call's durable finish."""
    monkeypatch.setattr(room_audio, "RoomIO", FakeRoomIO)
    room, _, _ = room_with_caller()
    call_audio = RoomCallAudio(cast(rtc.Room, room))
    await call_audio.connect(cast(AgentSession[None], FakeSession()))
    options = FakeRoomIO.instances[-1].options
    assert options.close_on_disconnect is False
    assert options.delete_room_on_close is False
    await call_audio.aclose()
    assert room.handlers["track_published"] == []
    assert FakeRoomIO.instances[-1].closed


async def test_voice_isolation_is_applied_before_session_input(monkeypatch) -> None:
    """Fails if caller audio reaches VAD/STT without the selected cleanup, if cleanup is
    enhanced by a second AGC, or if connect enables input before the bridge attaches."""
    from livekit.plugins import krisp

    monkeypatch.setattr(room_audio, "RoomIO", FakeRoomIO)
    room, _, _ = room_with_caller()
    processor = krisp.voice_isolation(auth_provider=krisp.auth.livekit_cloud())
    call_audio = RoomCallAudio(cast(rtc.Room, room), processor)
    session = FakeSession()
    await call_audio.connect(cast(AgentSession[None], session))
    options = FakeRoomIO.instances[-1].options
    assert options.audio_input.noise_cancellation is processor
    assert options.audio_input.auto_gain_control is False
    assert session.input.audio is None
    await call_audio.aclose()
    processor.close()  # Fake RoomIO has no input stream to own processor cleanup.
