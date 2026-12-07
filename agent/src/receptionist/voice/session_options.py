"""The `AgentSession` with every LiveKit default the voice design depends on switched off.

Voice design §6.1: LiveKit is plumbing and decides nothing. The session gets no LLM (so no
automatic reply), LiveKit's own interruption is off (only our `stop()` cuts a line, with
`SpeechHandle.interrupt(force=True)`), audio keeps flowing to the STT while the receptionist
speaks (`discard_audio_if_uninterruptible` off and no AEC warm-up), a stopped line is never
resumed, nothing is generated preemptively, the turn detector is the one passed in (LiveKit
never auto-picks), and a started session records and exports nothing.

`tests/voice/test_session_options.py` pins each setting so a LiveKit upgrade can't silently
re-enable one.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Any

from livekit.agents import Agent, AgentSession, TurnHandlingOptions
from livekit.agents.stt import STT
from livekit.agents.tts import TTS
from livekit.agents.vad import VAD
from livekit.agents.voice.turn import TurnDetectionMode


@dataclass(frozen=True)
class EndpointingSettings:
    """How long LiveKit waits after the caller's speech before committing the turn: at least
    `min_delay_seconds`, and up to `max_delay_seconds` when the turn detector thinks the
    caller isn't done."""

    min_delay_seconds: float
    max_delay_seconds: float
    transcription_timeout_seconds: float = 1.0

    def __post_init__(self) -> None:
        if (
            not isfinite(self.transcription_timeout_seconds)
            or self.transcription_timeout_seconds <= 0
        ):
            raise ValueError(
                "EndpointingSettings.transcription_timeout_seconds must be finite and > 0"
            )
        if self.min_delay_seconds < 0:
            raise ValueError(
                f"EndpointingSettings.min_delay_seconds must be >= 0, got {self.min_delay_seconds}"
            )
        if self.max_delay_seconds < self.min_delay_seconds:
            raise ValueError(
                f"EndpointingSettings.max_delay_seconds ({self.max_delay_seconds}) must be >= "
                f"min_delay_seconds ({self.min_delay_seconds})"
            )


def build_session(
    stt: STT[Any],  # the parameter is the plugin's extra event names; plugins leave it open
    tts: TTS[Any],
    vad: VAD,
    turn_detection: TurnDetectionMode,
    endpointing: EndpointingSettings,
) -> AgentSession[None]:
    """The session for one call. Start it with `start_session`, never `session.start`."""
    if turn_detection is None:
        # Typed as required, but config is read at runtime: LiveKit treats a missing detector
        # as "auto-pick", which chooses the cloud model whenever LiveKit keys are set (§6.9).
        raise ValueError(
            "build_session: turn_detection is required (the configured local or cloud "
            "detector); LiveKit must never auto-pick one"
        )
    turn_handling: TurnHandlingOptions = {
        "turn_detection": turn_detection,
        "endpointing": {
            "mode": "fixed",
            "min_delay": endpointing.min_delay_seconds,
            "max_delay": endpointing.max_delay_seconds,
        },
        "interruption": {
            "enabled": False,
            "discard_audio_if_uninterruptible": False,
            "resume_false_interruption": False,
        },
        "preemptive_generation": {"enabled": False},
    }
    return AgentSession[None](
        stt=stt,
        tts=tts,
        vad=vad,
        turn_handling=turn_handling,
        # The warm-up replaces the caller's audio with silence for the STT during the first
        # seconds the receptionist speaks; a caller answering the greeting would be unheard.
        aec_warmup_duration=None,
        # Our renderer owns the exact TTS text (voice Task 1 review ruling).
        tts_text_transforms=[],
        # Without this LiveKit never releases a noise turn with no STT words.
        transcription_timeout=endpointing.transcription_timeout_seconds,
    )


async def start_session(session: AgentSession[None], agent: Agent) -> None:
    """Starts the session with recording and every LiveKit Cloud export off (audio,
    transcript, traces, logs), whatever the LiveKit job asks for (main spec §2)."""
    await session.start(agent, record=False)
