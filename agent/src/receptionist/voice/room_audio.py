"""A browser call's audio: the LiveKit room through RoomIO (web design §4.5).

The caller's audio is subscribed only here, so a call that never connects audio (a blocked
number, a call before onboarding) never receives it. `connect` hands VoiceCall the room
input and output without leaving input enabled, preserving the Plan 2 order: the event bridge
attaches before caller audio flows.
"""

from __future__ import annotations

from livekit import rtc
from livekit.agents import AgentSession
from livekit.agents.voice.io import AudioInput, AudioOutput
from livekit.agents.voice.room_io import AudioInputOptions, RoomIO, RoomOptions


class RoomCallAudio:
    def __init__(
        self, room: rtc.Room, noise_cancellation: rtc.FrameProcessor[rtc.AudioFrame] | None = None
    ) -> None:
        self._room = room
        self._noise_cancellation = noise_cancellation
        self._room_io: RoomIO | None = None
        self._is_listening = False

    async def connect(self, session: AgentSession[None]) -> tuple[AudioInput, AudioOutput]:
        if self._room_io is not None:
            raise RuntimeError("RoomCallAudio.connect: a call connects its room audio once")
        self._subscribe_caller_audio()
        room_io = RoomIO(
            session,
            self._room,
            options=RoomOptions(
                audio_input=AudioInputOptions(
                    noise_cancellation=self._noise_cancellation,
                    auto_gain_control=self._noise_cancellation is None,
                ),
                text_input=False,
                text_output=False,
                video_input=False,
                close_on_disconnect=False,  # the worker turns a departure into CallerHungUp
                delete_room_on_close=False,  # the worker deletes the room after the finish
            ),
        )
        self._room_io = room_io
        await room_io.start()
        audio_in, audio_out = room_io.audio_input, room_io.audio_output
        # RoomIO.start attached the input synchronously; detach it until the bridge is ready.
        session.input.audio = None
        if audio_in is None or audio_out is None:
            raise RuntimeError("RoomIO started without room audio input or output")
        return audio_in, audio_out

    async def aclose(self) -> None:
        if self._is_listening:
            self._room.off("track_published", self._on_track_published)
            self._is_listening = False
        if self._room_io is not None:
            await self._room_io.aclose()

    def _subscribe_caller_audio(self) -> None:
        for participant in self._room.remote_participants.values():
            for publication in participant.track_publications.values():
                self._subscribe_if_audio(publication)
        self._room.on("track_published", self._on_track_published)
        self._is_listening = True

    def _on_track_published(
        self, publication: rtc.RemoteTrackPublication, participant: rtc.RemoteParticipant
    ) -> None:
        self._subscribe_if_audio(publication)

    @staticmethod
    def _subscribe_if_audio(publication: rtc.RemoteTrackPublication) -> None:
        if publication.kind == rtc.TrackKind.KIND_AUDIO:
            publication.set_subscribed(True)
