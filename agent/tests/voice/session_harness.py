"""A real `AgentSession`, built by `build_session`, running on the fake plugins.

The harness records the session events the gate tests read (user state changes with the agent
state at that moment, conversation items, created speeches) and the turns that reached the
agent's turn hook.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from livekit.agents import (
    AgentSession,
    ConversationItemAddedEvent,
    SpeechCreatedEvent,
    StopResponse,
    UserStateChangedEvent,
    llm,
)

from receptionist.voice.agent import ReceptionistAgent
from receptionist.voice.session_options import EndpointingSettings, build_session, start_session
from tests.voice.fake_plugins import (
    CallerAudioInput,
    CallerScript,
    CollectingAudioOutput,
    FakeSTT,
    FakeTTS,
    FakeTurnDetector,
    FakeVAD,
)

FAST_ENDPOINTING = EndpointingSettings(min_delay_seconds=0.2, max_delay_seconds=1.0)


class RecordingAgent(ReceptionistAgent):
    """`ReceptionistAgent` that also records each turn its hook received and each
    `StopResponse` the hook raised. The hook's behaviour is the real agent's."""

    def __init__(self) -> None:
        super().__init__()
        self.turns_seen: list[str] = []
        self.stop_responses = 0

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        self.turns_seen.append(new_message.text_content or "")
        try:
            await super().on_user_turn_completed(turn_ctx, new_message)
        except StopResponse:
            self.stop_responses += 1
            raise


@dataclass
class UserStateSeen:
    new_state: str
    agent_state: str


@dataclass
class SessionHarness:
    session: AgentSession[None]
    agent: RecordingAgent
    script: CallerScript
    vad: FakeVAD
    stt: FakeSTT
    tts: FakeTTS
    turn_detector: FakeTurnDetector
    audio_out: CollectingAudioOutput
    user_states: list[UserStateSeen] = field(default_factory=list)
    items_added: list[llm.ChatMessage] = field(default_factory=list)
    speeches_created: list[SpeechCreatedEvent] = field(default_factory=list)

    def user_texts_added(self) -> list[str]:
        return [m.text_content or "" for m in self.items_added if m.role == "user"]

    async def wait_until(
        self, condition: Callable[[], bool], *, timeout_seconds: float, what: str
    ) -> None:
        deadline = time.monotonic() + timeout_seconds
        while not condition():
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out after {timeout_seconds} s waiting for {what}")
            await asyncio.sleep(0.01)


@asynccontextmanager
async def running_session(
    script: CallerScript,
    *,
    seconds_per_char: float = 0.02,
    endpointing: EndpointingSettings = FAST_ENDPOINTING,
) -> AsyncIterator[SessionHarness]:
    fake_vad = FakeVAD(script)
    fake_stt = FakeSTT(script)
    fake_tts = FakeTTS(seconds_per_char=seconds_per_char)
    detector = FakeTurnDetector()
    session = build_session(fake_stt, fake_tts, fake_vad, detector, endpointing)
    audio_out = CollectingAudioOutput()
    session.input.audio = CallerAudioInput(script)
    session.output.audio = audio_out
    agent = RecordingAgent()
    harness = SessionHarness(
        session, agent, script, fake_vad, fake_stt, fake_tts, detector, audio_out
    )

    def on_user_state(ev: UserStateChangedEvent) -> None:
        harness.user_states.append(UserStateSeen(ev.new_state, session.agent_state))

    def on_item(ev: ConversationItemAddedEvent) -> None:
        if isinstance(ev.item, llm.ChatMessage):
            harness.items_added.append(ev.item)

    def on_speech(ev: SpeechCreatedEvent) -> None:
        harness.speeches_created.append(ev)

    session.on("user_state_changed", on_user_state)
    session.on("conversation_item_added", on_item)
    session.on("speech_created", on_speech)
    await start_session(session, agent)
    try:
        yield harness
    finally:
        await session.aclose()
        await audio_out.aclose()
